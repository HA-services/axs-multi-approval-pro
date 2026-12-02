import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.safe_eval import datetime, safe_eval, time

try:  # Odoo 20
    from odoo.api import ormcache
except ImportError:
    from odoo.tools import ormcache

_logger = logging.getLogger(__name__)

FIELD_MODES = [('none', 'None'), ('optional', 'Optional'), ('required', 'Required')]
REQUEST_FIELDS = ('amount', 'date', 'period', 'partner', 'reference', 'quantity', 'attachment')


def clear_approval_cache(env, cache='default'):
    """Clear the cached approval configuration (the API differs between versions)."""
    transaction = getattr(env, 'transaction', None)
    if transaction is not None and hasattr(transaction, 'invalidate_ormcache'):  # Odoo 20
        transaction.invalidate_ormcache(cache)
    elif hasattr(env.registry, 'clear_cache'):  # Odoo 17 to 19
        try:
            env.registry.clear_cache(cache)
        except KeyError:  # Odoo 17 and 18 have no 'stable' cache
            env.registry.clear_cache('default', 'templates')
    else:  # Odoo 16
        env.registry.clear_caches()


class AxsApprovalType(models.Model):
    _name = 'axs.approval.type'
    _description = 'Approval Type'
    _order = 'sequence, id'

    name = fields.Char(required=True, translate=True)
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    color = fields.Integer()
    description = fields.Text(translate=True, help='Shown on the dashboard and on new requests.')
    company_id = fields.Many2one('res.company', default=lambda self: self.env.company,
                                 help='Leave empty to use this approval type in every company.')
    target = fields.Selection(
        [('request', 'Stand-alone requests'), ('document', 'Documents of a model')],
        default='request', required=True,
        help='Stand-alone: people create requests from the Approvals app. '
             'Documents: purchase orders, invoices or any other record need approval when they match the conditions.')

    # ---------------------------------------------------------------- documents
    model_id = fields.Many2one('ir.model', string='Document Model', ondelete='cascade',
                               domain=[('transient', '=', False)])
    model_name = fields.Char(related='model_id.model', string='Model Name', store=True)
    domain = fields.Char(string='Conditions', default='[]',
                         help='Documents that match these conditions need approval.')
    amount_field_id = fields.Many2one(
        'ir.model.fields', string='Amount Field', ondelete='set null',
        domain="[('model_id', '=', model_id), ('ttype', 'in', ('float', 'monetary', 'integer'))]",
        help='Amount used for the thresholds of the levels and shown on requests.')
    lock_actions = fields.Boolean(
        string='Lock Document Actions', default=True,
        help='While approval is needed or pending, the buttons of the document are hidden and refused, '
             'except the approval buttons and the allowed actions.')
    allowed_methods = fields.Char(
        string='Always Allowed Buttons',
        help='Technical names of buttons that stay available, separated by commas, for example '
             'action_rfq_send,print_quotation.')
    constraint_field_ids = fields.Many2many(
        'ir.model.fields', 'axs_approval_type_constraint_rel', 'type_id', 'field_id',
        string='Locked While Pending', domain="[('model_id', '=', model_id)]",
        help='These fields cannot be changed while the request waits for approval.')
    readonly_field_ids = fields.Many2many(
        'ir.model.fields', 'axs_approval_type_readonly_rel', 'type_id', 'field_id',
        string='Locked After Approval', domain="[('model_id', '=', model_id)]",
        help='These fields cannot be changed once the document is approved.')
    approved_action_id = fields.Many2one(
        'ir.actions.server', string='Server Action on Approval', domain="[('model_id', '=', model_id)]")
    approved_method = fields.Char(
        string='Button on Approval', help='Technical name of a button of the document to run on approval, '
                                          'for example button_confirm.')
    refused_action_id = fields.Many2one(
        'ir.actions.server', string='Server Action on Refusal', domain="[('model_id', '=', model_id)]")
    refused_method = fields.Char(string='Button on Refusal')

    # ---------------------------------------------------------------- stand-alone requests
    amount_mode = fields.Selection(FIELD_MODES, string='Amount', default='none', required=True)
    date_mode = fields.Selection(FIELD_MODES, string='Date', default='none', required=True)
    period_mode = fields.Selection(FIELD_MODES, string='Period', default='none', required=True)
    partner_mode = fields.Selection(FIELD_MODES, string='Contact', default='none', required=True)
    reference_mode = fields.Selection(FIELD_MODES, string='Reference', default='none', required=True)
    quantity_mode = fields.Selection(FIELD_MODES, string='Quantity', default='none', required=True)
    attachment_mode = fields.Selection(FIELD_MODES, string='Documents', default='optional', required=True)

    # ---------------------------------------------------------------- flow
    level_ids = fields.One2many('axs.approval.level', 'type_id', string='Approval Levels', copy=True)
    quick_request = fields.Boolean(
        string='Submit Directly', help='Request Approval on a document submits the request at once, '
                                       'without opening the request form.')
    requester_can_approve = fields.Boolean(
        string='Requester Can Approve', help='When off, the requester is never asked to approve their own request.')
    fallback_user_id = fields.Many2one(
        'res.users', string='Fallback Approver',
        help='Asked when no approver is found for a level, for example an employee without a manager.')
    refuse_reason_required = fields.Boolean(string='Reason Required on Refusal', default=True)
    notify_mail = fields.Boolean(string='E-mail Notifications', default=True)
    notify_activity = fields.Boolean(string='Activities for Approvers', default=True)
    reminder_days = fields.Integer(
        string='Remind After (Days)', default=2,
        help='Approvers who have not answered after this many days get a reminder. 0 disables reminders.')

    # ---------------------------------------------------------------- dashboard
    to_review_count = fields.Integer(compute='_compute_counts')
    my_pending_count = fields.Integer(compute='_compute_counts')
    pending_count = fields.Integer(compute='_compute_counts')
    approved_count = fields.Integer(compute='_compute_counts')

    _reminder_positive = models.Constraint(
        'CHECK(reminder_days >= 0)',
        'Reminder days cannot be negative.',
    )

    @api.depends_context('uid')
    def _compute_counts(self):
        # counts use explicit domains (own requests, own approvals) and skip the record rules for speed;
        # totals are only computed for administrators, who see every request anyway
        Request = self.env['axs.approval.request'].sudo()
        review_ids = self.env['axs.approval.request']._search_can_review('=', True)[0][2]
        to_review = count_by_type(Request, [('id', 'in', review_ids)], self.ids)
        mine = count_by_type(Request, [('user_id', '=', self.env.uid), ('state', '=', 'pending')], self.ids)
        manager = self.env.user.has_group('axs_multi_approval.group_approval_manager')
        pending = count_by_type(Request, [('state', '=', 'pending')], self.ids) if manager else {}
        approved = count_by_type(Request, [('state', '=', 'approved')], self.ids) if manager else {}
        for rec in self:
            rec.to_review_count = to_review.get(rec.id, 0)
            rec.my_pending_count = mine.get(rec.id, 0)
            rec.pending_count = pending.get(rec.id, 0)
            rec.approved_count = approved.get(rec.id, 0)

    # ---------------------------------------------------------------- checks
    @api.constrains('target', 'model_id', 'domain')
    def _check_document(self):
        for rec in self:
            if rec.target != 'document':
                continue
            if not rec.model_id:
                raise ValidationError(_('Choose the document model of the approval type "%s".') % rec.name)
            if rec.model_id.model.startswith(('axs.approval.', 'ir.', 'res.users', 'res.groups', 'mail.')):
                raise ValidationError(_('Approvals cannot be applied to %s.') % rec.model_id.model)
            try:
                domain = rec._axs_domain()
                self.env[rec.model_id.model].sudo().search_count(domain)
            except Exception as error:  # noqa: BLE001  any invalid domain is a user mistake
                raise ValidationError(_('The conditions of "%(name)s" are not valid: %(error)s',
                                        name=rec.name, error=error)) from error

    @api.constrains('approved_method', 'refused_method', 'model_id', 'allowed_methods')
    def _check_methods(self):
        for rec in self:
            names = [rec.approved_method, rec.refused_method] + rec._axs_allowed_methods()
            for name in filter(None, names):
                if name.startswith('_') or not name.replace('_', '').isalnum():
                    raise ValidationError(_('"%s" is not a valid button name.') % name)
                if rec.model_id and not callable(getattr(self.env[rec.model_id.model], name, None)):
                    raise ValidationError(_('The model %(model)s has no button "%(name)s".',
                                            model=rec.model_id.model, name=name))

    @api.constrains('level_ids', 'target')
    def _check_levels(self):
        for rec in self:
            if not rec.level_ids:
                raise ValidationError(_('Add at least one approval level to "%s".') % rec.name)

    # ---------------------------------------------------------------- helpers
    def _axs_domain(self):
        self.ensure_one()
        return safe_eval(self.domain or '[]', {'uid': self.env.uid, 'user': self.env.user, 'time': time,
                                               'datetime': datetime, 'company_id': self.env.company.id,
                                               'company_ids': self.env.companies.ids})

    def _axs_allowed_methods(self):
        return [name.strip() for name in (self.allowed_methods or '').split(',') if name.strip()]

    @api.model
    @ormcache()
    def _axs_config(self):
        """Approval types of each document model, for the checks done on every write and button."""
        config = {}
        types = self.sudo().with_context(active_test=True).search([('target', '=', 'document')])
        for rec in types:
            config.setdefault(rec.model_name, []).append({
                'id': rec.id,
                'lock': rec.lock_actions,
                'allowed': tuple(rec._axs_allowed_methods()),
                'constraint': tuple(rec.constraint_field_ids.mapped('name')),
                'readonly': tuple(rec.readonly_field_ids.mapped('name')),
            })
        return config

    @api.model
    def _axs_check_button(self, model, method, ids):
        """Refuse a header button of a document locked by an approval (called by the web client)."""
        if model not in self._axs_config():
            return
        binding = self.env['axs.approval.binding'].sudo().search([('model_name', '=', model)], limit=1)
        if method not in (binding.header_methods or '').split(','):
            return
        records = self.env[model].browse(ids).exists()
        states = self.env['axs.approval.request'].sudo()._axs_document_states(records)
        for record in records:
            info = states.get(record.id)
            if not info or info['state'] not in ('required', 'pending', 'review', 'refused'):
                continue
            approval_type = self.sudo().browse(info['type_id'])
            if approval_type.lock_actions and method not in approval_type._axs_allowed_methods():
                raise UserError(_('%(document)s needs approval (%(type)s) before you can do this. '
                                  'Use Request Approval, or wait for the approvers.',
                                  document=record.display_name, type=approval_type.name))

    # ---------------------------------------------------------------- CRUD
    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        if any(rec.target == 'document' for rec in records):
            records._axs_sync_documents()
        clear_approval_cache(self.env)
        return records

    def write(self, vals):
        old_models = set(self.mapped('model_name'))
        result = super().write(vals)
        clear_approval_cache(self.env)
        if {'target', 'model_id', 'active', 'lock_actions', 'allowed_methods', 'constraint_field_ids',
                'readonly_field_ids'} & set(vals):
            self._axs_sync_documents(old_models)
        return result

    def unlink(self):
        old_models = set(self.mapped('model_name'))
        result = super().unlink()
        clear_approval_cache(self.env)
        self.env['axs.approval.type']._axs_sync_documents(old_models)
        return result

    @api.onchange('model_id')
    def _onchange_model_id(self):
        self.amount_field_id = False
        self.constraint_field_ids = False
        self.readonly_field_ids = False
        self.approved_action_id = False
        self.refused_action_id = False
        if self.model_id:
            fields_ = self.env[self.model_id.model]._fields
            for name in ('amount_total', 'amount', 'amount_untaxed'):
                if name in fields_:
                    self.amount_field_id = self.env['ir.model.fields']._get(self.model_id.model, name)
                    break

    def _axs_sync_documents(self, extra_models=()):
        """Create or remove the approval bar on the forms of every model that uses approval types."""
        Binding = self.env['axs.approval.binding'].sudo()
        types = self.sudo().with_context(active_test=True).search([('target', '=', 'document')])
        wanted = set(types.mapped('model_name'))
        for binding in Binding.search([]):
            if binding.model_name not in wanted or binding.model_name not in self.env:
                binding._axs_remove()
        for model in sorted(wanted | {m for m in (extra_models or ()) if m}):
            if model in wanted and model in self.env:
                Binding._axs_build(model)

    def _register_hook(self):
        """Rebuild the approval bars after modules are installed or updated: their forms may have changed."""
        result = super()._register_hook()
        try:
            with self.env.cr.savepoint():
                self.sudo()._axs_sync_documents()
        except Exception:  # noqa: BLE001  never block the server start because of a generated view
            _logger.exception('Approval bars could not be rebuilt')
        return result

    # ---------------------------------------------------------------- dashboard actions
    def action_new_request(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'axs.approval.request',
            'view_mode': 'form',
            'target': 'current',
            'context': {'default_type_id': self.id},
        }

    def _axs_requests_action(self, name, domain):
        action = self.env['ir.actions.act_window']._for_xml_id('axs_multi_approval.action_approval_request_all')
        action.update({'name': name, 'domain': domain, 'context': {'default_type_id': self.id}})
        return action

    def action_to_review(self):
        self.ensure_one()
        return self._axs_requests_action(_('To Review'), [('type_id', '=', self.id), ('can_review', '=', True)])

    def action_my_requests(self):
        self.ensure_one()
        return self._axs_requests_action(_('My Requests'), [('type_id', '=', self.id), ('user_id', '=', self.env.uid)])

    def action_all_requests(self):
        self.ensure_one()
        return self._axs_requests_action(self.name, [('type_id', '=', self.id)])

    def action_open_documents(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.name,
            'res_model': self.model_name,
            'view_mode': 'list,form',
            'domain': self._axs_domain(),
        }


def count_by_type(Request, domain, type_ids):
    full = domain + [('type_id', 'in', type_ids)]
    if _legacy_read_group(Request):
        return {g['type_id'][0]: g['type_id_count'] for g in Request.read_group(full, ['type_id'], ['type_id'])}
    return {group.id: number for group, number in Request._read_group(full, ['type_id'], ['__count'])}


def _legacy_read_group(model):
    """Odoo 16 has the old _read_group signature (domain, fields, groupby)."""
    import inspect
    return 'aggregates' not in inspect.signature(type(model)._read_group).parameters


class AxsApprovalLevel(models.Model):
    _name = 'axs.approval.level'
    _description = 'Approval Level'
    _order = 'sequence, id'

    type_id = fields.Many2one('axs.approval.type', required=True, ondelete='cascade')
    sequence = fields.Integer(default=10)
    name = fields.Char(required=True, translate=True)
    approver_kind = fields.Selection([
        ('users', 'Specific users'),
        ('group', 'Members of a group'),
        ('manager', "Requester's manager"),
        ('coach', "Requester's coach"),
        ('department_manager', "Requester's department manager"),
        ('record_user', 'User on the document'),
    ], string='Approvers', default='users', required=True)
    user_ids = fields.Many2many('res.users', string='Users', domain=[('share', '=', False)])
    group_id = fields.Many2one('res.groups', string='Group')
    record_field_id = fields.Many2one(
        'ir.model.fields', string='Document Field', ondelete='cascade',
        domain="[('model_id', '=', parent.model_id), ('ttype', '=', 'many2one'), ('relation', '=', 'res.users')]",
        help='For example the purchase representative of a purchase order.')
    rule = fields.Selection([
        ('any', 'One of them'),
        ('all', 'All of them'),
        ('min', 'A minimum number'),
    ], string='Who Must Approve', default='any', required=True)
    min_count = fields.Integer(string='Minimum Approvals', default=2)
    min_amount = fields.Float(string='From Amount',
                              help='The level applies only from this amount. 0 applies it always.')

    _min_count_positive = models.Constraint(
        'CHECK(min_count >= 1)',
        'The minimum number of approvals must be at least 1.',
    )
    _min_amount_positive = models.Constraint(
        'CHECK(min_amount >= 0)',
        'The amount threshold cannot be negative.',
    )

    @api.constrains('approver_kind', 'user_ids', 'group_id', 'record_field_id')
    def _check_approvers(self):
        for level in self:
            if level.approver_kind == 'users' and not level.user_ids:
                raise ValidationError(_('Choose the users of the level "%s".') % level.name)
            if level.approver_kind == 'group' and not level.group_id:
                raise ValidationError(_('Choose the group of the level "%s".') % level.name)
            if level.approver_kind == 'record_user':
                if level.type_id.target != 'document':
                    raise ValidationError(_('"User on the document" needs an approval type for documents.'))
                if not level.record_field_id:
                    raise ValidationError(_('Choose the document field of the level "%s".') % level.name)

    def _axs_approvers(self, request):
        """Users who must approve this level for a request, before delegation."""
        self.ensure_one()
        users = self.env['res.users']
        if self.approver_kind == 'users':
            users = self.user_ids
        elif self.approver_kind == 'group':
            users = self.group_id.sudo().users if 'users' in self.group_id._fields else self.group_id.sudo().user_ids
        elif self.approver_kind == 'record_user':
            record = request._axs_document()
            if record:
                users = record.sudo()[self.record_field_id.name]
        else:
            employee = self.env['hr.employee'].sudo().search(
                [('user_id', '=', request.user_id.id), '|', ('company_id', '=', False),
                 ('company_id', '=', request.company_id.id or self.env.company.id)], limit=1)
            if self.approver_kind == 'manager':
                users = employee.parent_id.user_id
            elif self.approver_kind == 'coach':
                users = employee.coach_id.user_id
            elif self.approver_kind == 'department_manager':
                users = employee.department_id.manager_id.user_id
        return users.filtered(lambda u: u.active and not u.share)

