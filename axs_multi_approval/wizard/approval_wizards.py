from odoo import _, api, fields, models
from odoo.exceptions import UserError

PRESETS = {
    'purchase': {
        'label': 'Purchase orders', 'model': 'purchase.order', 'amount': 'amount_total',
        'domain': [('state', 'in', ['draft', 'sent'])], 'group': 'purchase.group_purchase_manager',
        'allowed': ['action_rfq_send', 'print_quotation', 'button_cancel'],
        'fields': ['order_line', 'partner_id', 'currency_id'], 'record_user': 'user_id',
    },
    'sale': {
        'label': 'Sales orders', 'model': 'sale.order', 'amount': 'amount_total',
        'domain': [('state', 'in', ['draft', 'sent'])], 'group': 'sales_team.group_sale_manager',
        'allowed': ['action_quotation_send', 'action_cancel', 'action_preview_sale_order'],
        'fields': ['order_line', 'partner_id', 'pricelist_id'], 'record_user': 'user_id',
    },
    'vendor_bill': {
        'label': 'Vendor bills', 'model': 'account.move', 'amount': 'amount_total',
        'domain': [('move_type', '=', 'in_invoice'), ('state', '=', 'draft')], 'group': 'account.group_account_manager',
        'allowed': [], 'fields': ['invoice_line_ids', 'partner_id'], 'record_user': 'invoice_user_id',
    },
    'customer_invoice': {
        'label': 'Customer invoices', 'model': 'account.move', 'amount': 'amount_total',
        'domain': [('move_type', '=', 'out_invoice'), ('state', '=', 'draft')],
        'group': 'account.group_account_manager', 'allowed': ['action_invoice_sent'],
        'fields': ['invoice_line_ids', 'partner_id'], 'record_user': 'invoice_user_id',
    },
    'payment': {
        'label': 'Payments', 'model': 'account.payment', 'amount': 'amount',
        'domain': [('state', '=', 'draft')], 'group': 'account.group_account_manager',
        'allowed': [], 'fields': ['amount', 'partner_id', 'journal_id'], 'record_user': False,
    },
    'delivery': {
        'label': 'Deliveries', 'model': 'stock.picking', 'amount': False,
        'domain': [('picking_type_code', '=', 'outgoing'), ('state', 'not in', ['done', 'cancel'])],
        'group': 'stock.group_stock_manager', 'allowed': ['action_assign', 'do_print_picking'],
        'fields': ['move_ids', 'partner_id'], 'record_user': 'user_id',
    },
    'manufacturing': {
        'label': 'Manufacturing orders', 'model': 'mrp.production', 'amount': False,
        'domain': [('state', '=', 'draft')], 'group': 'mrp.group_mrp_manager',
        'allowed': [], 'fields': ['product_qty', 'move_raw_ids'], 'record_user': 'user_id',
    },
}


class AxsApprovalDecisionWizard(models.TransientModel):
    _name = 'axs.approval.refuse.wizard'
    _description = 'Approve or Refuse a Request'

    request_id = fields.Many2one('axs.approval.request', required=True)
    decision = fields.Selection([('approve', 'Approve'), ('refuse', 'Refuse')], default='refuse', required=True)
    reason = fields.Text(string='Comment')
    reason_required = fields.Boolean(related='request_id.type_id.refuse_reason_required')

    def action_confirm(self):
        self.ensure_one()
        if self.decision == 'approve':
            self.request_id.action_approve(comment=self.reason)
        else:
            self.request_id.action_refuse(reason=self.reason)
        return {'type': 'ir.actions.act_window_close'}


class AxsApprovalTemplateWizard(models.TransientModel):
    _name = 'axs.approval.template.wizard'
    _description = 'Create an Approval Type from a Template'

    preset = fields.Selection(selection='_selection_preset', string='Template', required=True)
    name = fields.Char(string='Approval Type Name')
    min_amount = fields.Float(string='Approval Needed From', default=5000.0,
                              help='Documents with an amount from this value need approval. 0: all of them.')
    has_amount = fields.Boolean(compute='_compute_has_amount')
    approver_kind = fields.Selection([
        ('group', 'Managers of the app'),
        ('users', 'Specific users'),
        ('manager', "Requester's manager"),
    ], default='group', required=True, string='First Level Approvers')
    user_ids = fields.Many2many('res.users', string='Users', domain=[('share', '=', False)])
    second_level = fields.Boolean(string='Second Level')
    second_user_ids = fields.Many2many('res.users', 'axs_approval_template_second_rel', 'wizard_id', 'user_id',
                                       string='Second Level Users', domain=[('share', '=', False)])
    second_min_amount = fields.Float(string='Second Level From', default=20000.0)
    lock_fields = fields.Boolean(string='Lock Lines and Partner', default=True)

    @api.model
    def _selection_preset(self):
        return [(key, preset['label']) for key, preset in PRESETS.items() if preset['model'] in self.env]

    @api.depends('preset')
    def _compute_has_amount(self):
        for wizard in self:
            wizard.has_amount = bool(wizard.preset and PRESETS[wizard.preset]['amount'])

    @api.onchange('preset')
    def _onchange_preset(self):
        if self.preset:
            self.name = _('%s approval') % PRESETS[self.preset]['label']

    def action_create(self):
        self.ensure_one()
        preset = PRESETS[self.preset]
        model = preset['model']
        if model not in self.env:
            raise UserError(_('The app of this template is not installed.'))
        Model = self.env[model]
        Fields = self.env['ir.model.fields']
        domain = list(preset['domain'])
        if preset['amount'] and self.min_amount:
            domain.append((preset['amount'], '>=', self.min_amount))
        levels = []
        first = {'sequence': 10, 'name': _('Approval')}
        if self.approver_kind == 'group':
            group = self.env.ref(preset['group'], raise_if_not_found=False)
            if not group:
                raise UserError(_('The managers group of this app was not found; choose users instead.'))
            first.update(approver_kind='group', group_id=group.id)
        elif self.approver_kind == 'users':
            if not self.user_ids:
                raise UserError(_('Choose the approvers.'))
            first.update(approver_kind='users', user_ids=[(6, 0, self.user_ids.ids)])
        else:
            first.update(approver_kind='manager')
        levels.append((0, 0, first))
        if self.second_level:
            if not self.second_user_ids:
                raise UserError(_('Choose the users of the second level.'))
            levels.append((0, 0, {'sequence': 20, 'name': _('Second approval'), 'approver_kind': 'users',
                                  'user_ids': [(6, 0, self.second_user_ids.ids)],
                                  'min_amount': self.second_min_amount if preset['amount'] else 0.0}))
        locked = [Fields._get(model, name).id for name in preset['fields'] if name in Model._fields] \
            if self.lock_fields else []
        allowed = [name for name in preset['allowed'] if callable(getattr(Model, name, None))]
        approval_type = self.env['axs.approval.type'].create({
            'name': self.name or preset['label'],
            'target': 'document',
            'model_id': self.env['ir.model']._get(model).id,
            'domain': repr(domain),
            'amount_field_id': Fields._get(model, preset['amount']).id if preset['amount'] else False,
            'allowed_methods': ','.join(allowed),
            'constraint_field_ids': [(6, 0, locked)],
            'readonly_field_ids': [(6, 0, locked)],
            'level_ids': levels,
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'axs.approval.type',
            'res_id': approval_type.id,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'current',
        }
