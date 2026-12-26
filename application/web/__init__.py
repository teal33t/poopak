"""
Flask application factory and initialization.

This module provides the application factory pattern with dependency injection
for infrastructure components, repositories, and services.
"""

import logging

import flask_login
from flask import Flask, abort, redirect, request, send_from_directory, url_for
from flask_wtf.csrf import CSRFProtect

from application.config import Settings, settings
from application.config.constants import QUEUE_HIGH_PRIORITY
from application.infrastructure.database import DatabaseConnection
from application.infrastructure.logging_config import configure_logging
from application.infrastructure.queue import QueueFactory, WorkerType
from application.repositories.document_repository import DocumentRepository
from application.repositories.user_repository import UserRepository
from application.services.api_token_service import ApiTokenService
from application.mcp.context import McpContext
from application.services.authentication_service import AuthenticationService
from application.services.crawler_service import CrawlerService
from application.services.detection_service import DetectionService
from application.services.elasticsearch_service import ElasticsearchService
from application.services.export_service import ExportService
from application.services.job_service import JobService, prepare_crawl_engine
from application.services.scheduler_service import SchedulerService
from application.services.saved_search_service import SavedSearchService
from application.services.share_service import ShareService
from application.services.seed_service import SeedService
from application.services.watch_service import WatchService
from application.services.worker_service import WorkerService
from application.web.services.report_service import ReportService
from application.web.services.search_service import SearchService

from .captchar import SessionCaptcha
from application.models import User
from .error_tracking import init_error_tracking

logger = logging.getLogger(__name__)


def create_app(config: Settings = None) -> Flask:
    """
    Application factory with dependency injection.

    Creates and configures the Flask application with all necessary
    infrastructure, repositories, and services initialized and injected.

    Args:
        config: Optional configuration settings (uses default if None)

    Returns:
        Configured Flask application instance
    """
    if config is None:
        config = settings

    app = Flask(__name__)

    # Configure Flask application
    app.config["WTF_CSRF_ENABLED"] = config.WTF_CSRF_ENABLED
    app.config["BOOTSTRAP_SERVE_LOCAL"] = True
    app.config["REDIS_URL"] = config.redis_uri
    app.config["QUEUES"] = QUEUE_HIGH_PRIORITY
    app.config["SECRET_KEY"] = config.SECRET_KEY
    app.config["SESSION_TYPE"] = config.SESSION_TYPE
    app.config["CAPTCHA_ENABLE"] = config.CAPTCHA_ENABLE
    app.config["CAPTCHA_LENGTH"] = config.CAPTCHA_LENGTH

    # Configure logging
    configure_logging(app)

    # Initialize error tracking for production
    error_tracker = init_error_tracking(app)
    app.error_tracker = error_tracker

    # Initialize infrastructure layer
    db_connection = DatabaseConnection(config)
    queue_factory = QueueFactory(config)

    # Initialize Elasticsearch service if enabled
    elasticsearch_service = None
    if config.ELASTICSEARCH_ENABLED:
        try:
            # Parse hosts from comma-separated string to list
            es_hosts = [host.strip() for host in config.ELASTICSEARCH_HOSTS.split(',')]
            
            elasticsearch_service = ElasticsearchService(
                hosts=es_hosts,
                index_name=config.ELASTICSEARCH_INDEX,
                timeout=config.ELASTICSEARCH_TIMEOUT
            )
            
            # Create index on startup if it doesn't exist
            if elasticsearch_service.is_available():
                elasticsearch_service.create_index()
                logger.info("Elasticsearch service initialized successfully")
            else:
                logger.warning("Elasticsearch service created but not available")
                elasticsearch_service = None
        except Exception as e:
            logger.error(f"Failed to initialize Elasticsearch service: {e}")
            elasticsearch_service = None
    else:
        logger.info("Elasticsearch is disabled in configuration")

    # Initialize repositories
    database = db_connection.get_database()
    document_repository = DocumentRepository(database, elasticsearch_service)
    user_repository = UserRepository(database)

    # Initialize services
    authentication_service = AuthenticationService(user_repository)
    crawler_service = CrawlerService(document_repository, queue_factory, config)
    detection_service = DetectionService(document_repository, queue_factory, config)
    worker_service = WorkerService(queue_factory)
    seed_service = SeedService(database, queue_factory, config)
    job_service = JobService(database, queue_factory, config)
    scheduler_service = SchedulerService(database, queue_factory, config)
    watch_service = WatchService(database, queue_factory, config)
    export_service = ExportService(database, config)
    saved_search_service = SavedSearchService(database)
    share_service = ShareService(database, config)
    api_token_service = ApiTokenService(database)
    
    # Initialize web services
    search_service = SearchService(document_repository, elasticsearch_service)
    report_service = ReportService(document_repository)

    # Store dependencies in app context for view access
    app.db_connection = db_connection
    app.queue_factory = queue_factory
    app.document_repository = document_repository
    app.user_repository = user_repository
    app.authentication_service = authentication_service
    app.crawler_service = crawler_service
    app.detection_service = detection_service
    app.worker_service = worker_service
    app.seed_service = seed_service
    app.job_service = job_service
    app.scheduler_service = scheduler_service
    app.watch_service = watch_service
    app.export_service = export_service
    app.saved_search_service = saved_search_service
    app.share_service = share_service
    app.api_token_service = api_token_service
    app.mcp_context = McpContext(config, database, queue_factory)
    app.search_service = search_service
    app.report_service = report_service
    app.elasticsearch_service = elasticsearch_service
    app.settings = config

    # Crawl schema (indexes, legacy backfill) and recovery of dead batch slices.
    try:
        prepare_crawl_engine(config, database, queue_factory)
    except Exception as exc:
        logger.warning(f"Crawl engine startup preparation failed: {exc}")

    # Initialize Flask-Login
    login_manager = flask_login.LoginManager()
    login_manager.init_app(app)
    login_manager.session_protection = "strong"
    login_manager.login_view = "auth.login"
    login_manager.login_message = ""

    @login_manager.user_loader
    def load_user(user_id):
        """
        Load user by ID for Flask-Login.

        Args:
            user_id: The user ID (username)

        Returns:
            User instance if found, None otherwise
        """
        try:
            user_data = user_repository.find_by_id(user_id)
            if not user_data:
                return None
            return User(user_data["_id"])
        except Exception as e:
            logger.error(f"Error loading user {user_id}: {str(e)}")
            return None

    @login_manager.unauthorized_handler
    def unauthorized_callback():
        """Handle unauthorized access attempts."""
        return redirect(url_for("auth.login"))

    # Initialize CSRF protection
    csrf = CSRFProtect()
    csrf.init_app(app)

    # Initialize captcha
    captcha = SessionCaptcha(app)
    app.captcha = captcha
    # Store in extensions for decorator access
    if not hasattr(app, "extensions"):
        app.extensions = {}
    app.extensions["captcha"] = captcha

    # Register blueprints
    from .auth import authbp

    app.register_blueprint(authbp, url_prefix="/auth")

    from .search import searchbp

    app.register_blueprint(searchbp)

    from .scanner import scannerbp

    app.register_blueprint(scannerbp, url_prefix="/scanner")

    from .dashboard import dashboardbp

    app.register_blueprint(dashboardbp, url_prefix="/dashboard")

    from .share import sharebp

    app.register_blueprint(sharebp)

    from .api import api_bp

    csrf.exempt(api_bp)
    app.register_blueprint(api_bp, url_prefix="/api/v1")

    from .mcp import mcpbp

    csrf.exempt(mcpbp)
    app.register_blueprint(mcpbp)

    # Custom routes
    @app.route("/screenshots/<path:filename>")
    @flask_login.login_required
    def screenshots_path(filename):
        """
        Serve screenshot files.

        Args:
            filename: The screenshot filename (without .png extension)

        Returns:
            Screenshot file response
        """
        _filename = f"{filename}.png"
        return send_from_directory(config.SCREENSHOT_UPLOAD_DIR, _filename)

    @app.route("/archives/<path:filename>")
    @flask_login.login_required
    def archives_path(filename):
        """
        Serve document archive files behind the admin login.

        HTML snapshots are untrusted page content: they are always downloaded
        as attachments so they can never execute scripts on this origin. PDFs
        are inline by default with a sandbox CSP; PNG previews are inline.
        """
        name = filename.rsplit("/", 1)[-1]
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in ("html", "png", "pdf"):
            abort(404)
        attachment = ext == "html" or request.args.get("download") == "1"
        response = send_from_directory(config.ARCHIVE_UPLOAD_DIR, name, as_attachment=attachment)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if ext == "html":
            response.headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        elif ext == "pdf":
            response.headers["Content-Security-Policy"] = "sandbox"
        return response

    @app.route("/health")
    def health_check():
        """
        Health check endpoint for Docker and monitoring systems.

        Returns:
            JSON response with service status
        """
        from flask import jsonify
        
        health_status = {
            "status": "healthy",
            "service": "onion-crawler",
            "components": {}
        }
        
        # Check MongoDB
        try:
            db_connection.get_client().admin.command('ping')
            health_status["components"]["mongodb"] = "healthy"
        except Exception as e:
            health_status["components"]["mongodb"] = "unhealthy"
            health_status["status"] = "degraded"
            logger.warning(f"MongoDB health check failed: {e}")
        
        # Check Redis
        try:
            queue_factory.get_connection(WorkerType.PANEL).ping()
            health_status["components"]["redis"] = "healthy"
        except Exception as e:
            health_status["components"]["redis"] = "unhealthy"
            health_status["status"] = "degraded"
            logger.warning(f"Redis health check failed: {e}")
        
        # Check Elasticsearch
        try:
            if elasticsearch_service and elasticsearch_service.is_available():
                health_status["components"]["elasticsearch"] = "healthy"
            else:
                health_status["components"]["elasticsearch"] = "unavailable"
        except Exception as e:
            health_status["components"]["elasticsearch"] = "unhealthy"
            logger.warning(f"Elasticsearch health check failed: {e}")
        
        status_code = 200 if health_status["status"] == "healthy" else 503
        return jsonify(health_status), status_code

    # Register error handlers
    from .errors import register_error_handlers as register_app_error_handlers
    register_app_error_handlers(app)

    # Register filters
    register_filters(app)

    logger.info("Flask application initialized successfully")

    return app





def register_filters(app: Flask) -> None:
    """
    Register Jinja2 filters for the application.

    Args:
        app: Flask application instance
    """
    from .filters import datetimeformat, durationformat, limitbody

    app.jinja_env.filters["datetimeformat"] = datetimeformat
    app.jinja_env.filters["durationformat"] = durationformat
    app.jinja_env.filters["limitbody"] = limitbody


# Create default application instance for backward compatibility
app = create_app()
