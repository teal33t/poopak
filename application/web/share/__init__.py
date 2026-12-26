from flask import Blueprint

sharebp = Blueprint("share", __name__)

from . import views
