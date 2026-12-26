from flask import Blueprint

mcpbp = Blueprint("mcp", __name__)

from . import views
