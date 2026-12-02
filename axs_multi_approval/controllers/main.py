from odoo import http
from odoo.http import request

from odoo.addons.web.controllers.dataset import DataSet


class AxsApprovalDataSet(DataSet):
    """Buttons of a document waiting for approval are refused on the server, not only hidden."""

    @http.route()
    def call_button(self, model, method, args, kwargs, *rest, **kw):
        ids = args[0] if args and isinstance(args[0], list) else []
        if ids:
            request.env['axs.approval.type']._axs_check_button(model, method, ids)
        return super().call_button(model, method, args, kwargs, *rest, **kw)
