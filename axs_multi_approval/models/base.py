from odoo import _, models
from odoo.exceptions import UserError


class Base(models.AbstractModel):
    """Fields of documents locked while their approval is pending, or once they are approved."""
    _inherit = 'base'

    def write(self, vals):
        if (self and self.env.registry.ready and not self.env.su and not self._transient
                and not self.env.context.get('axs_approval_bypass') and 'axs.approval.type' in self.env):
            config = self.env['axs.approval.type']._axs_config().get(self._name)
            if config:
                self._axs_approval_check_write(vals, config)
        return super().write(vals)

    def _axs_approval_check_write(self, vals, config):
        states = self.env['axs.approval.request'].sudo()._axs_document_states(self)
        by_type = {item['id']: item for item in config}
        for record in self:
            info = states.get(record.id)
            if not info or info['state'] not in ('pending', 'review', 'approved'):
                continue
            item = by_type.get(info['type_id'])
            if not item:
                continue
            locked = item['constraint'] if info['state'] in ('pending', 'review') else item['readonly']
            changed = sorted(set(locked) & set(vals))
            if changed:
                labels = ', '.join(self._fields[name].string for name in changed if name in self._fields)
                if info['state'] == 'approved':
                    raise UserError(_('%(document)s is approved: %(fields)s can no longer be changed.',
                                      document=record.display_name, fields=labels))
                raise UserError(_('%(document)s is waiting for approval: %(fields)s cannot be changed now.',
                                  document=record.display_name, fields=labels))
