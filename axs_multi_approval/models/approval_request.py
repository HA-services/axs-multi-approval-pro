import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .approval_binding import STATE_FIELD

_logger = logging.getLogger(__name__)

STATES = [
    ('draft', 'Draft'),
    ('pending', 'Waiting for Approval'),
    ('approved', 'Approved'),
    ('refused', 'Refused'),
    ('cancel', 'Cancelled'),
]


class AxsApprovalRequest(models.Model):
    _name = 'axs.approval.request'
    _description = 'Approval Request'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'
    _check_company_auto = True

    name = fields.Char(string='Reference', required=True, copy=False, readonly=True, default='/', index=True)
    title = fields.Char(string='Subject', required=True, tracking=True)
    type_id = fields.Many2one('axs.approval.type', string='Approval Type', required=True, tracking=True,
                              check_company=True, ondelete='restrict', index=True)
    target = fields.Selection(related='type_id.target')
    company_id = fields.Many2one('res.company', default=lambda self: self.env.company, required=True)
    user_id = fields.Many2one('res.users', string='Requested By', default=lambda self: self.env.user,
                              required=True, tracking=True, index=True)
    state = fields.Selection(STATES, default='draft', required=True, tracking=True, copy=False, index=True)
    description = fields.Html()

    # document
    res_model = fields.Char(string='Document Model', readonly=True, index=True)
    res_id = fields.Integer(string='Document ID', readonly=True, index=True)
    document_name = fields.Char(string='Document', readonly=True)

    # values (stand-alone requests, and the amount of documents)
    amount = fields.Monetary(tracking=True)
    currency_id = fields.Many2one('res.currency', default=lambda self: self.env.company.currency_id)
    date = fields.Date()
    date_from = fields.Date(string='From')
    date_to = fields.Date(string='To')
    partner_id = fields.Many2one('res.partner', string='Contact')
    reference = fields.Char(string='External Reference')
    quantity = fields.Float()
    amount_mode = fields.Selection(related='type_id.amount_mode', string='Amount Rule')
    date_mode = fields.Selection(related='type_id.date_mode', string='Date Rule')
    period_mode = fields.Selection(related='type_id.period_mode', string='Period Rule')
    partner_mode = fields.Selection(related='type_id.partner_mode', string='Contact Rule')
    reference_mode = fields.Selection(related='type_id.reference_mode', string='External Reference Rule')
    quantity_mode = fields.Selection(related='type_id.quantity_mode', string='Quantity Rule')
    attachment_mode = fields.Selection(related='type_id.attachment_mode', string='Documents Rule')

    # flow
    line_ids = fields.One2many('axs.approval.request.line', 'request_id', string='Approvals', copy=False)
    level_sequence = fields.Integer(string='Current Level Order', copy=False)
    level_name = fields.Char(string='Current Level', copy=False)
    date_submitted = fields.Datetime(string='Submitted On', copy=False, readonly=True)
    date_done = fields.Datetime(string='Decided On', copy=False, readonly=True)
    refuse_reason = fields.Text(copy=False, readonly=True)
    can_review = fields.Boolean(compute='_compute_can_review', search='_search_can_review')
    is_requester = fields.Boolean(compute='_compute_can_review')
    approver_ids = fields.Many2many('res.users', compute='_compute_approver_ids', string='Waiting For')

    # ---------------------------------------------------------------- computes
    @api.depends_context('uid')
    @api.depends('line_ids.state', 'line_ids.user_id', 'state', 'user_id')
    def _compute_can_review(self):
        for rec in self:
            rec.can_review = rec.state == 'pending' and any(
                line.state == 'waiting' and line.user_id.id == self.env.uid for line in rec.line_ids)
            rec.is_requester = rec.user_id.id == self.env.uid

    def _search_can_review(self, operator, value):
        lines = self.env['axs.approval.request.line'].sudo().search(
            [('user_id', '=', self.env.uid), ('state', '=', 'waiting'), ('request_id.state', '=', 'pending')])
        if operator in ('in', 'not in'):  # Odoo 19+ normalizes '=' to 'in'
            positive = (operator == 'in') == (True in value)
        else:
            positive = (operator == '=' and value) or (operator == '!=' and not value)
        return [('id', 'in' if positive else 'not in', lines.mapped('request_id').ids)]

    @api.depends('line_ids.state', 'line_ids.user_id')
    def _compute_approver_ids(self):
        for rec in self:
            rec.approver_ids = rec.line_ids.filtered(lambda l: l.state == 'waiting').mapped('user_id')

    # ---------------------------------------------------------------- CRUD
    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', '/') == '/':
                vals['name'] = self.env['ir.sequence'].next_by_code('axs.approval.request') or '/'
            if not vals.get('title') and vals.get('type_id'):
                vals['title'] = self.env['axs.approval.type'].browse(vals['type_id']).name
        return super().create(vals_list)

    def write(self, vals):
        protected = {'type_id', 'res_model', 'res_id', 'amount', 'user_id'}
        if protected & set(vals) and not self.env.su and not self.env.context.get('axs_approval_flow'):
            if any(rec.state not in ('draft',) for rec in self):
                raise UserError(_('Only draft requests can be changed.'))
        return super().write(vals)

    def unlink(self):
        if any(rec.state not in ('draft', 'cancel') for rec in self) and not self.env.su:
            raise UserError(_('Only draft or cancelled requests can be deleted.'))
        return super().unlink()

    @api.onchange('type_id')
    def _onchange_type_id(self):
        if self.type_id and (not self.title or self.title == self._origin.type_id.name):
            self.title = self.type_id.name

    # ---------------------------------------------------------------- document helpers
    def _axs_document(self):
        self.ensure_one()
        if not self.res_model or self.res_model not in self.env:
            return None
        return self.env[self.res_model].browse(self.res_id).exists() or None

    @api.model
    def axs_compute_document_state(self, records):
        """Compute of the ``x_axs_approval_state`` field added to documents with approval types."""
        if not isinstance(records, models.BaseModel) or STATE_FIELD not in records._fields:
            raise ValidationError(_('Invalid call.'))
        states = self._axs_document_states(records)
        for record in records:
            info = states.get(record.id) if record.id else None
            record[STATE_FIELD] = info['state'] if info else 'none'

    @api.model
    def _axs_document_states(self, records):
        """``{id: {'state', 'type_id', 'request_id'}}`` for documents, in one query per approval type.

        none: no approval needed; required: needs approval, not requested yet; pending: waiting for others;
        review: waiting for the current user; approved; refused (and still needing approval).
        """
        ids = [rid for rid in records.ids if isinstance(rid, int)]
        config = self.env['axs.approval.type']._axs_config().get(records._name)
        if not ids or not config:
            return {}
        types = self.env['axs.approval.type'].sudo().browse([c['id'] for c in config])
        requests = self.sudo().search([('res_model', '=', records._name), ('res_id', 'in', ids),
                                       ('type_id', 'in', types.ids), ('state', '!=', 'cancel')], order='id desc')
        latest = {}
        for request in requests:
            latest.setdefault(request.res_id, request)
        review = set(self.env['axs.approval.request.line'].sudo().search([
            ('request_id', 'in', requests.ids), ('user_id', '=', self.env.uid), ('state', '=', 'waiting'),
        ]).mapped('request_id').ids)
        matching = {}
        documents = records.browse(ids).sudo().with_context(active_test=False)
        for approval_type in types:
            try:
                for rid in documents.filtered_domain(approval_type._axs_domain()).ids:
                    matching.setdefault(rid, approval_type.id)
            except Exception:  # noqa: BLE001  a domain broken by a later module change must not break forms
                _logger.exception('Approval conditions of %s could not be evaluated', approval_type.name)
        result = {}
        for rid in ids:
            request = latest.get(rid)
            if request and request.state == 'pending':
                state = 'review' if request.id in review else 'pending'
                result[rid] = {'state': state, 'type_id': request.type_id.id, 'request_id': request.id}
            elif request and request.state == 'approved':
                result[rid] = {'state': 'approved', 'type_id': request.type_id.id, 'request_id': request.id}
            elif rid in matching:
                refused = request and request.state == 'refused' and request.type_id.id == matching[rid]
                result[rid] = {'state': 'refused' if refused else 'required', 'type_id': matching[rid],
                               'request_id': request.id if request else False}
        return result

    @api.model
    def axs_document_action(self, kind, records):
        """Buttons of the approval bar on documents (called by generated server actions)."""
        if not isinstance(records, models.BaseModel) or kind not in ('request', 'approve', 'refuse', 'open'):
            raise ValidationError(_('Invalid call.'))
        record = records[:1]
        if not record:
            return False
        if hasattr(record, 'check_access'):  # Odoo 18+
            record.check_access('read')
        else:
            record.check_access_rule('read')
        info = self._axs_document_states(record).get(record.id)
        if not info:
            raise UserError(_('%s does not need approval.') % record.display_name)
        request = self.browse(info['request_id']) if info.get('request_id') else self
        if kind == 'request':
            if info['state'] not in ('required', 'refused'):
                raise UserError(_('An approval request already exists for %s.') % record.display_name)
            approval_type = self.env['axs.approval.type'].browse(info['type_id'])
            draft = self.search([('res_model', '=', record._name), ('res_id', '=', record.id),
                                 ('type_id', '=', approval_type.id), ('state', '=', 'draft')], limit=1)
            if not draft:
                draft = self.create(self._axs_document_values(approval_type, record))
            if approval_type.quick_request:
                draft.action_submit()
                return False
            action = draft._axs_form_action(target='new')
            action['context'] = {'axs_approval_dialog': True}
            return action
        if kind == 'approve':
            request.action_approve()
            return False
        if kind == 'refuse':
            return request.action_refuse_wizard()
        return request.sudo()._axs_form_action() if request else False

    @api.model
    def _axs_document_values(self, approval_type, record):
        approval_type = approval_type.sudo()
        values = {
            'type_id': approval_type.id,
            'title': '%s: %s' % (approval_type.name, record.display_name),
            'res_model': record._name,
            'res_id': record.id,
            'document_name': record.display_name,
            'company_id': (record.company_id.id if 'company_id' in record._fields and record.company_id
                           else self.env.company.id),
        }
        if approval_type.amount_field_id and approval_type.amount_field_id.name in record._fields:
            values['amount'] = record[approval_type.amount_field_id.name]
            if 'currency_id' in record._fields and record.currency_id:
                values['currency_id'] = record.currency_id.id
        if 'partner_id' in record._fields and record._fields['partner_id'].comodel_name == 'res.partner':
            values['partner_id'] = record.partner_id.id
        return values

    def _axs_form_action(self, target='current'):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.name,
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': target,
        }

    def action_open_document(self):
        self.ensure_one()
        record = self._axs_document()
        if not record:
            raise UserError(_('The document of this request no longer exists.'))
        return {
            'type': 'ir.actions.act_window',
            'res_model': record._name,
            'res_id': record.id,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'current',
        }

    # ---------------------------------------------------------------- flow
    def _axs_check_values(self):
        for rec in self:
            approval_type = rec.type_id
            missing = []
            checks = [
                ('amount_mode', rec.amount, _('Amount')),
                ('date_mode', rec.date, _('Date')),
                ('period_mode', rec.date_from and rec.date_to, _('Period')),
                ('partner_mode', rec.partner_id, _('Contact')),
                ('reference_mode', rec.reference, _('External Reference')),
                ('quantity_mode', rec.quantity, _('Quantity')),
            ]
            if approval_type.target == 'request':
                for mode, value, label in checks:
                    if approval_type[mode] == 'required' and not value:
                        missing.append(label)
                if approval_type.attachment_mode == 'required' and not rec.sudo().message_attachment_count:
                    missing.append(_('Documents'))
            if missing:
                raise UserError(_('Fill in before submitting: %s.') % ', '.join(missing))
            if rec.date_from and rec.date_to and rec.date_from > rec.date_to:
                raise UserError(_('The period ends before it starts.'))
            if rec.amount < 0 or rec.quantity < 0:
                raise UserError(_('Amounts and quantities cannot be negative.'))
            if approval_type.target == 'document' and not rec._axs_document():
                raise UserError(_('The document of this request no longer exists.'))

    def _axs_levels(self):
        """Levels that apply to the request, grouped by order: [(sequence, levels)]."""
        self.ensure_one()
        groups = {}
        for level in self.type_id.sudo().level_ids.sorted('sequence'):
            if level.min_amount and self.amount < level.min_amount:
                continue
            groups.setdefault(level.sequence, self.env['axs.approval.level'].sudo())
            groups[level.sequence] |= level
        return sorted(groups.items(), key=lambda item: item[0])

    def action_submit(self):
        for rec in self:
            if rec.state != 'draft':
                raise UserError(_('Only draft requests can be submitted.'))
            if rec.user_id != self.env.user and not self.env.user.has_group(
                    'axs_multi_approval.group_approval_manager'):
                raise AccessError(_('Only the requester can submit this request.'))
            rec._axs_check_values()
            if rec.target == 'document':
                record = rec._axs_document()
                amount_field = rec.type_id.sudo().amount_field_id
                if amount_field and amount_field.name in record._fields:
                    rec.with_context(axs_approval_flow=True).amount = record[amount_field.name]
            rec.sudo().with_context(axs_approval_flow=True).write({
                'state': 'pending', 'date_submitted': fields.Datetime.now(), 'refuse_reason': False,
                'date_done': False})
            rec.sudo().line_ids.unlink()
            rec.message_post(body=_('Submitted for approval.'), subtype_xmlid='mail.mt_note')
            rec._axs_document_message(_('Approval requested: %s') % rec.name)
            rec._axs_start_level(after=None)
        if self.env.context.get('axs_approval_dialog'):
            return {'type': 'ir.actions.act_window_close'}
        return True

    def _axs_start_level(self, after):
        """Create the approval lines of the next level after ``after`` (an order), or approve the request."""
        self.ensure_one()
        approval_type = self.type_id.sudo()
        for sequence, levels in self._axs_levels():
            if after is not None and sequence <= after:
                continue
            lines = []
            for level in levels:
                approvers = level._axs_approvers(self)
                if not approval_type.requester_can_approve:
                    approvers -= self.user_id
                if not approvers and approval_type.fallback_user_id:
                    approvers = approval_type.fallback_user_id
                if not approvers:
                    raise UserError(_('No approver found for the level "%(level)s" of %(request)s. Set the '
                                      'approvers of the level or a fallback approver on the approval type.',
                                      level=level.name, request=self.name))
                for user in approvers:
                    delegate = self.env['axs.approval.delegation'].sudo()._axs_delegate(user, self.type_id)
                    lines.append({
                        'request_id': self.id,
                        'level_id': level.id,
                        'level_sequence': sequence,
                        'level_name': level.name,
                        'user_id': (delegate or user).id,
                        'delegated_from_id': user.id if delegate else False,
                        'rule': level.rule,
                        'min_count': level.min_count,
                    })
            created = self.env['axs.approval.request.line'].sudo().create(lines)
            self.sudo().with_context(axs_approval_flow=True).write({
                'level_sequence': sequence, 'level_name': ', '.join(levels.mapped('name'))})
            created._axs_notify()
            return created
        self._axs_finish('approved')
        return self.env['axs.approval.request.line']

    def _axs_level_done(self, lines):
        """Every level of the group (same order) must be satisfied by its own rule."""
        for level in lines.mapped('level_id'):
            level_lines = lines.filtered(lambda l, lv=level: l.level_id == lv and l.state != 'cancel')
            approved = len(level_lines.filtered(lambda l: l.state == 'approved'))
            total = len(level_lines)
            rule = level_lines[:1].rule
            needed = {'any': 1, 'all': total}.get(rule, min(level_lines[:1].min_count, total))
            if approved < needed:
                return False
        return True

    def action_approve(self, comment=False):
        for rec in self:
            if rec.state != 'pending':
                raise UserError(_('%s is not waiting for approval.') % rec.name)
            mine = rec.sudo().line_ids.filtered(
                lambda l: l.state == 'waiting' and l.user_id.id == self.env.uid
                and l.level_sequence == rec.level_sequence)
            if not mine:
                raise AccessError(_('You are not an approver of %s at this level.') % rec.name)
            mine.write({'state': 'approved', 'date': fields.Datetime.now(), 'comment': comment or False})
            mine._axs_close_activities()
            rec.message_post(body=_('Approved by %(user)s (%(level)s).%(comment)s', user=self.env.user.name,
                                    level=rec.level_name, comment=(' ' + comment) if comment else ''),
                             subtype_xmlid='mail.mt_note')
            current = rec.sudo().line_ids.filtered(lambda l: l.level_sequence == rec.level_sequence)
            if rec._axs_level_done(current):
                rest = current.filtered(lambda l: l.state == 'waiting')
                rest.write({'state': 'cancel'})
                rest._axs_close_activities()
                rec._axs_start_level(after=rec.level_sequence)
        return True

    def action_refuse(self, reason=False):
        for rec in self:
            if rec.state != 'pending':
                raise UserError(_('%s is not waiting for approval.') % rec.name)
            if rec.type_id.refuse_reason_required and not (reason or '').strip():
                raise UserError(_('Give the reason of the refusal.'))
            mine = rec.sudo().line_ids.filtered(
                lambda l: l.state == 'waiting' and l.user_id.id == self.env.uid
                and l.level_sequence == rec.level_sequence)
            if not mine:
                raise AccessError(_('You are not an approver of %s at this level.') % rec.name)
            mine.write({'state': 'refused', 'date': fields.Datetime.now(), 'comment': reason or False})
            rest = rec.sudo().line_ids.filtered(lambda l: l.state == 'waiting')
            rest.write({'state': 'cancel'})
            (mine | rest)._axs_close_activities()
            rec.sudo().with_context(axs_approval_flow=True).refuse_reason = reason or False
            rec._axs_finish('refused')
        return True

    def action_refuse_wizard(self):
        self.ensure_one()
        if not self.can_review:
            raise AccessError(_('You are not an approver of %s at this level.') % self.name)
        return {
            'type': 'ir.actions.act_window',
            'name': _('Refuse %s') % self.name,
            'res_model': 'axs.approval.refuse.wizard',
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'new',
            'context': {'default_request_id': self.id},
        }

    def action_approve_wizard(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Approve %s') % self.name,
            'res_model': 'axs.approval.refuse.wizard',
            'view_mode': 'form',
            'views': [(self.env.ref('axs_multi_approval.view_approval_approve_wizard').id, 'form')],
            'target': 'new',
            'context': {'default_request_id': self.id, 'default_decision': 'approve'},
        }

    def action_cancel(self):
        for rec in self:
            if rec.state not in ('draft', 'pending'):
                raise UserError(_('Only draft or pending requests can be cancelled.'))
            if not rec.is_requester and not self.env.user.has_group('axs_multi_approval.group_approval_manager'):
                raise AccessError(_('Only the requester or an approval manager can cancel %s.') % rec.name)
            lines = rec.sudo().line_ids.filtered(lambda l: l.state == 'waiting')
            lines.write({'state': 'cancel'})
            lines._axs_close_activities()
            rec.sudo().with_context(axs_approval_flow=True).write({'state': 'cancel', 'date_done': fields.Datetime.now()})
            rec.message_post(body=_('Cancelled by %s.') % self.env.user.name, subtype_xmlid='mail.mt_note')
        return True

    def action_draft(self):
        for rec in self:
            if rec.state not in ('refused', 'cancel'):
                raise UserError(_('Only refused or cancelled requests can go back to draft.'))
            if not rec.is_requester and not self.env.user.has_group('axs_multi_approval.group_approval_manager'):
                raise AccessError(_('Only the requester can reopen %s.') % rec.name)
            rec.sudo().with_context(axs_approval_flow=True).write({'state': 'draft', 'level_sequence': 0,
                                                                   'level_name': False})
        return True

    def _axs_finish(self, state):
        self.ensure_one()
        self.sudo().with_context(axs_approval_flow=True).write({'state': state, 'date_done': fields.Datetime.now()})
        approval_type = self.type_id.sudo()
        if state == 'approved':
            text = _('%s has been approved.') % self.name
        else:
            text = _('%(name)s has been refused: %(reason)s', name=self.name, reason=self.refuse_reason or '-')
        if approval_type.notify_mail:
            self.message_post(body=text, partner_ids=self.user_id.partner_id.ids, subtype_xmlid='mail.mt_comment')
        else:
            self.message_post(body=text, subtype_xmlid='mail.mt_note')
        self._axs_document_message(text)
        record = self._axs_document()
        if not record:
            return
        action = approval_type.approved_action_id if state == 'approved' else approval_type.refused_action_id
        method = approval_type.approved_method if state == 'approved' else approval_type.refused_method
        # the approver may have no rights on the document: the configured actions run with full rights,
        # still in the name of the approver (messages and logs show the approver)
        record = record.sudo().with_context(axs_approval_bypass=True)
        if action:
            action.sudo().with_context(active_model=record._name, active_id=record.id, active_ids=record.ids,
                                       axs_approval_bypass=True).run()
        if method:
            if method.startswith('_') or not callable(getattr(record, method, None)):
                raise UserError(_('The model %(model)s has no button "%(name)s".', model=record._name, name=method))
            getattr(record, method)()

    def _axs_document_message(self, body):
        record = self._axs_document()
        if record is not None and hasattr(record, 'message_post'):
            record.sudo().message_post(body=body, subtype_xmlid='mail.mt_note')

    # ---------------------------------------------------------------- reminders
    @api.model
    def _cron_remind(self):
        now = fields.Datetime.now()
        lines = self.env['axs.approval.request.line'].sudo().search([
            ('state', '=', 'waiting'), ('request_id.state', '=', 'pending'),
            ('request_id.type_id.reminder_days', '>', 0)])
        reminded = self.env['axs.approval.request.line']
        for line in lines:
            days = line.request_id.type_id.reminder_days
            last = line.reminded_on or line.create_date
            if last and last <= now - timedelta(days=days):
                reminded |= line
        for line in reminded:
            line.request_id.message_post(
                body=_('Reminder: %(name)s is waiting for the approval of %(user)s since %(date)s.',
                       name=line.request_id.name, user=line.user_id.name,
                       date=fields.Date.to_string(line.create_date.date())),
                partner_ids=line.user_id.partner_id.ids, subtype_xmlid='mail.mt_comment')
        reminded.write({'reminded_on': now})
        return len(reminded)


class AxsApprovalRequestLine(models.Model):
    _name = 'axs.approval.request.line'
    _description = 'Approval of a Request'
    _order = 'level_sequence, id'

    request_id = fields.Many2one('axs.approval.request', required=True, ondelete='cascade', index=True)
    level_id = fields.Many2one('axs.approval.level', string='Level Setting', ondelete='set null')
    level_sequence = fields.Integer(string='Level Order')
    level_name = fields.Char(string='Level')
    user_id = fields.Many2one('res.users', string='Approver', required=True, index=True)
    delegated_from_id = fields.Many2one('res.users', string='On Behalf Of')
    state = fields.Selection([
        ('waiting', 'Waiting'),
        ('approved', 'Approved'),
        ('refused', 'Refused'),
        ('cancel', 'Not Needed'),
    ], string='Status', default='waiting', required=True, index=True)
    rule = fields.Selection([('any', 'One of them'), ('all', 'All of them'), ('min', 'A minimum number')])
    min_count = fields.Integer()
    date = fields.Datetime(string='Answered On')
    comment = fields.Text()
    reminded_on = fields.Datetime()
    activity_id = fields.Many2one('mail.activity', ondelete='set null')
    company_id = fields.Many2one(related='request_id.company_id', store=True)

    def _axs_notify(self):
        for line in self:
            request = line.request_id
            approval_type = request.type_id.sudo()
            if approval_type.notify_activity:
                activity = request.sudo().activity_schedule(
                    'mail.mail_activity_data_todo', user_id=line.user_id.id,
                    summary=_('Approve %s') % request.name,
                    note=_('%(user)s asks for your approval: %(title)s',
                           user=request.user_id.name, title=request.title))
                line.activity_id = activity.id
            if approval_type.notify_mail:
                request.sudo().message_post(
                    body=_('%(name)s is waiting for your approval (%(level)s).', name=request.name,
                           level=line.level_name),
                    partner_ids=line.user_id.partner_id.ids, subtype_xmlid='mail.mt_comment')

    def _axs_close_activities(self):
        for line in self.filtered('activity_id'):
            activity = line.activity_id.exists()
            if not activity:
                continue
            if line.state in ('approved', 'refused'):
                activity.sudo().action_feedback(feedback=line.comment or dict(
                    self._fields['state'].selection).get(line.state))
            else:
                activity.sudo().unlink()
