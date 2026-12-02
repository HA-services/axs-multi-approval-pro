"""Install and uninstall hooks: the generated document views, buttons and state field belong to this module."""


def _env(env_or_cr, registry=None):
    from odoo import SUPERUSER_ID, api
    if registry is not None:  # Odoo 16 passes (cr, registry)
        return api.Environment(env_or_cr, SUPERUSER_ID, {})
    return env_or_cr


def post_init_hook(env_or_cr, registry=None):
    env = _env(env_or_cr, registry)
    env['axs.approval.type'].sudo()._axs_sync_documents()


def uninstall_hook(env_or_cr, registry=None):
    env = _env(env_or_cr, registry)
    env['axs.approval.binding'].sudo().search([])._axs_remove()
