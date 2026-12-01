from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class AxsApprovalDelegation(models.Model):
    _name = 'axs.approval.delegation'
    _description = 'Approval Delegation'
    _order = 'date_from desc, id desc'

    user_id = fields.Many2one('res.users', string='Approver', required=True, default=lambda self: self.env.user,
                              domain=[('share', '=', False)], index=True)
    delegate_id = fields.Many2one('res.users', string='Delegate To', required=True, domain=[('share', '=', False)])
    date_from = fields.Date(string='From', required=True, default=fields.Date.context_today)
    date_to = fields.Date(string='To', required=True)
    type_ids = fields.Many2many('axs.approval.type', string='Approval Types',
                                help='Leave empty to delegate every approval type.')
    note = fields.Char()
    active = fields.Boolean(default=True)

    @api.constrains('user_id', 'delegate_id', 'date_from', 'date_to')
    def _check_dates(self):
        for rec in self:
            if rec.user_id == rec.delegate_id:
                raise ValidationError(_('An approver cannot delegate to themselves.'))
            if rec.date_from > rec.date_to:
                raise ValidationError(_('The delegation ends before it starts.'))

    @api.model
    def _axs_delegate(self, user, approval_type, today=None):
        """Delegate of ``user`` today for this approval type, following a chain of up to five delegations."""
        today = today or fields.Date.context_today(self)
        seen = {user.id}
        current = user
        for _step in range(5):
            delegation = self.search([
                ('user_id', '=', current.id), ('date_from', '<=', today), ('date_to', '>=', today),
                '|', ('type_ids', '=', False), ('type_ids', 'in', approval_type.ids),
            ], limit=1)
            if not delegation or delegation.delegate_id.id in seen or not delegation.delegate_id.active:
                break
            current = delegation.delegate_id
            seen.add(current.id)
        return current if current != user else self.env['res.users']
