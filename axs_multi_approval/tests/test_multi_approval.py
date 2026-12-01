from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

STATE = 'x_axs_approval_state'


def _groups_field(env):
    return 'group_ids' if 'group_ids' in env['res.users']._fields else 'groups_id'


@tagged('post_install', '-at_install', 'axs_apv')
class TestMultiApproval(TransactionCase):

    def setUp(self):
        if hasattr(self.registry, 'reset_changes'):
            self.addCleanup(self.registry.reset_changes)
        super().setUp()
        if hasattr(self.env, 'transaction') and hasattr(self.env.transaction, 'will_change_registry'):
            self.env.transaction.will_change_registry()
        # approval types already configured in the database are not part of these tests
        self.env['axs.approval.type'].search([]).write({'active': False})
        Users = self.env['res.users'].with_context(no_reset_password=True)
        user_group = self.env.ref('base.group_user')
        groups = _groups_field(self.env)
        purchase_groups = user_group
        if 'purchase.order' in self.env:
            purchase_groups |= self.env.ref('purchase.group_purchase_user')

        def user(login, extra=None):
            return Users.create({'name': login.title(), 'login': login, 'email': '%s@example.com' % login,
                                 'company_id': self.env.company.id, 'company_ids': [(6, 0, self.env.company.ids)],
                                 groups: [(6, 0, (purchase_groups | (extra or user_group)).ids)]})

        self.requester = user('apv_requester')
        self.boss = user('apv_boss')
        self.cfo = user('apv_cfo')
        self.other = user('apv_other')
        self.third = user('apv_third')
        self.admin_apv = user('apv_admin', self.env.ref('axs_multi_approval.group_approval_manager'))
        Employee = self.env['hr.employee'].sudo()
        boss_employee = Employee.create({'name': 'Boss', 'user_id': self.boss.id})
        department = self.env['hr.department'].sudo().create({'name': 'APV Ops', 'manager_id': boss_employee.id})
        coach = Employee.create({'name': 'Coach', 'user_id': self.other.id})
        self.employee = Employee.create({'name': 'Requester', 'user_id': self.requester.id,
                                         'parent_id': boss_employee.id, 'coach_id': coach.id,
                                         'department_id': department.id})

    # ---------------------------------------------------------------- helpers
    def _type(self, **values):
        data = {
            'name': 'Equipment',
            'target': 'request',
            'amount_mode': 'required',
            'level_ids': [(0, 0, {'sequence': 10, 'name': 'Manager', 'approver_kind': 'manager'}),
                          (0, 0, {'sequence': 20, 'name': 'Finance', 'approver_kind': 'users',
                                  'user_ids': [(6, 0, self.cfo.ids)], 'min_amount': 1000})],
        }
        data.update(values)
        return self.env['axs.approval.type'].create(data)

    def _request(self, approval_type, **values):
        data = {'type_id': approval_type.id, 'title': 'Laptop', 'amount': 1500}
        data.update(values)
        return self.env['axs.approval.request'].with_user(self.requester).create(data)

    def _form_arch(self, model):
        Model = self.env[model]
        if hasattr(Model, 'get_views'):
            return Model.get_views([(False, 'form')])['views']['form']['arch']
        return Model.fields_view_get(view_type='form')['arch']

    # ---------------------------------------------------------------- stand-alone requests
    def test_standalone_levels_and_thresholds(self):
        approval_type = self._type()
        request = self._request(approval_type, amount=0)
        with self.assertRaises(UserError):
            request.action_submit()  # amount required
        request.amount = 1500
        request.action_submit()
        self.assertEqual(request.state, 'pending')
        self.assertEqual(request.line_ids.user_id, self.boss)
        self.assertTrue(request.activity_ids, 'approvers get an activity')
        with self.assertRaises(AccessError):
            request.with_user(self.cfo).action_approve()
        self.assertTrue(request.with_user(self.boss).can_review)
        request.with_user(self.boss).action_approve(comment='OK for me')
        self.assertEqual(request.state, 'pending')
        self.assertEqual(request.level_name, 'Finance')
        request.with_user(self.cfo).action_approve()
        self.assertEqual(request.state, 'approved')
        self.assertEqual(request.line_ids.mapped('state'), ['approved', 'approved'])
        self.assertFalse(request.activity_ids, 'activities are closed')
        # under the threshold the finance level is skipped
        small = self._request(approval_type, amount=200)
        small.action_submit()
        small.with_user(self.boss).action_approve()
        self.assertEqual(small.state, 'approved')
        self.assertEqual(small.line_ids.user_id, self.boss)

    def test_rules_all_and_minimum(self):
        approval_type = self._type(amount_mode='none', level_ids=[
            (0, 0, {'sequence': 10, 'name': 'Board', 'approver_kind': 'users', 'rule': 'min', 'min_count': 2,
                    'user_ids': [(6, 0, (self.boss | self.cfo | self.other).ids)]}),
            (0, 0, {'sequence': 20, 'name': 'Both', 'approver_kind': 'users', 'rule': 'all',
                    'user_ids': [(6, 0, (self.boss | self.third).ids)]}),
        ])
        request = self._request(approval_type, amount=0)
        request.action_submit()
        self.assertEqual(len(request.line_ids), 3)
        request.with_user(self.boss).action_approve()
        self.assertEqual(request.level_name, 'Board')
        request.with_user(self.other).action_approve()
        self.assertEqual(request.level_name, 'Both')
        cfo_line = request.line_ids.filtered(lambda l: l.user_id == self.cfo)
        self.assertEqual(cfo_line.state, 'cancel', 'not needed once the minimum is reached')
        request.with_user(self.third).action_approve()
        self.assertEqual(request.state, 'pending')
        request.with_user(self.boss).action_approve()
        self.assertEqual(request.state, 'approved')

    def test_parallel_levels_and_approver_kinds(self):
        group = self.env['res.groups'].create({'name': 'APV approvers'})
        group.write({'users' if 'users' in group._fields else 'user_ids': [(4, self.third.id)]})
        approval_type = self._type(amount_mode='none', level_ids=[
            (0, 0, {'sequence': 10, 'name': 'Coach', 'approver_kind': 'coach'}),
            (0, 0, {'sequence': 10, 'name': 'Department', 'approver_kind': 'department_manager'}),
            (0, 0, {'sequence': 20, 'name': 'Group', 'approver_kind': 'group', 'group_id': group.id}),
        ])
        request = self._request(approval_type, amount=0)
        request.action_submit()
        self.assertEqual(set(request.line_ids.mapped('user_id').ids), {self.other.id, self.boss.id})
        request.with_user(self.other).action_approve()
        self.assertEqual(request.level_name, 'Coach, Department', 'both levels of the same order are needed')
        request.with_user(self.boss).action_approve()
        self.assertEqual(request.level_name, 'Group')
        request.with_user(self.third).action_approve()
        self.assertEqual(request.state, 'approved')

    def test_refuse_reopen_cancel(self):
        approval_type = self._type()
        request = self._request(approval_type)
        request.action_submit()
        with self.assertRaises(UserError):
            request.with_user(self.boss).action_refuse(reason='')
        wizard = self.env['axs.approval.refuse.wizard'].with_user(self.boss).create(
            {'request_id': request.id, 'reason': 'Too expensive'})
        wizard.action_confirm()
        self.assertEqual(request.state, 'refused')
        self.assertEqual(request.refuse_reason, 'Too expensive')
        with self.assertRaises(UserError):
            request.with_user(self.boss).action_approve()
        request.with_user(self.requester).action_draft()
        request.with_user(self.requester).action_submit()
        self.assertEqual(request.line_ids.mapped('state'), ['waiting'])
        request.with_user(self.requester).action_cancel()
        self.assertEqual(request.state, 'cancel')
        with self.assertRaises(UserError):
            request.with_user(self.requester).write({'amount': 5})

    def test_requester_fallback_and_missing_approver(self):
        approval_type = self._type(level_ids=[
            (0, 0, {'name': 'Self', 'approver_kind': 'users', 'user_ids': [(6, 0, self.requester.ids)]})])
        request = self._request(approval_type)
        with self.assertRaises(UserError):
            request.action_submit()  # the requester cannot approve their own request
        approval_type.fallback_user_id = self.cfo
        request.action_submit()
        self.assertEqual(request.line_ids.user_id, self.cfo)
        approval_type.requester_can_approve = True
        own = self._request(approval_type)
        own.action_submit()
        self.assertEqual(own.line_ids.user_id, self.requester)

    def test_delegation(self):
        approval_type = self._type()
        today = fields.Date.context_today(self.env['axs.approval.delegation'])
        Delegation = self.env['axs.approval.delegation']
        with self.assertRaises(ValidationError):
            Delegation.create({'user_id': self.boss.id, 'delegate_id': self.boss.id, 'date_to': today})
        Delegation.with_user(self.boss).create({'user_id': self.boss.id, 'delegate_id': self.other.id,
                                                'date_from': today, 'date_to': today + timedelta(days=3)})
        Delegation.with_user(self.other).create({'user_id': self.other.id, 'delegate_id': self.third.id,
                                                 'date_from': today, 'date_to': today,
                                                 'type_ids': [(6, 0, approval_type.ids)]})
        with self.assertRaises(AccessError):
            Delegation.with_user(self.requester).create({'user_id': self.boss.id, 'delegate_id': self.third.id,
                                                         'date_to': today})
        request = self._request(approval_type, amount=10)
        request.action_submit()
        self.assertEqual(request.line_ids.user_id, self.third, 'chain of delegations followed')
        self.assertEqual(request.line_ids.delegated_from_id, self.boss)
        request.with_user(self.third).action_approve()
        self.assertEqual(request.state, 'approved')
        later = Delegation._axs_delegate(self.boss, approval_type, today=today + timedelta(days=10))
        self.assertFalse(later, 'expired delegations are ignored')

    def test_reminders(self):
        approval_type = self._type(reminder_days=2)
        request = self._request(approval_type)
        request.action_submit()
        self.assertEqual(self.env['axs.approval.request']._cron_remind(), 0)
        self.env.cr.execute('UPDATE axs_approval_request_line SET create_date = %s WHERE request_id = %s',
                            (fields.Datetime.now() - timedelta(days=3), request.id))
        self.env.invalidate_all() if hasattr(self.env, 'invalidate_all') else self.env.cache.invalidate()
        self.assertEqual(self.env['axs.approval.request']._cron_remind(), 1)
        self.assertEqual(self.env['axs.approval.request']._cron_remind(), 0, 'one reminder per period')

    def test_access(self):
        approval_type = self._type()
        request = self._request(approval_type)
        Request = self.env['axs.approval.request']
        self.assertFalse(Request.with_user(self.other).search([('id', '=', request.id)]))
        self.assertTrue(Request.with_user(self.admin_apv).search([('id', '=', request.id)]))
        request.action_submit()
        self.assertTrue(Request.with_user(self.boss).search([('id', '=', request.id)]), 'approvers see it')
        with self.assertRaises(AccessError):
            self.env['axs.approval.type'].with_user(self.requester).create(
                {'name': 'Nope', 'level_ids': [(0, 0, {'name': 'X', 'approver_kind': 'manager'})]})
        with self.assertRaises(AccessError):
            request.with_user(self.other).action_cancel()
        with self.assertRaises(UserError):
            request.unlink()
        with self.assertRaises(ValidationError):
            self._type(level_ids=[(0, 0, {'name': 'Nobody', 'approver_kind': 'users'})])
        with self.assertRaises(ValidationError):
            self._type(level_ids=[])

    def test_report_and_dashboard(self):
        approval_type = self._type()
        request = self._request(approval_type)
        request.action_submit()
        self.assertEqual(approval_type.with_user(self.boss).to_review_count, 1)
        self.assertEqual(approval_type.with_user(self.requester).my_pending_count, 1)
        self.assertEqual(approval_type.pending_count, 1)
        review = self.env['axs.approval.request'].with_user(self.boss).search(
            approval_type.with_user(self.boss).action_to_review()['domain'])
        self.assertEqual(review, request)
        report = self.env['ir.actions.report']._render_qweb_html(
            'axs_multi_approval.report_approval_request', request.ids)[0]
        self.assertIn(request.name.encode(), report)

    # ---------------------------------------------------------------- documents
    def _purchase_type(self, **values):
        if 'purchase.order' not in self.env:
            self.skipTest('purchase is not installed')
        Fields = self.env['ir.model.fields']
        data = {
            'name': 'Big purchases',
            'target': 'document',
            'model_id': self.env['ir.model']._get('purchase.order').id,
            'domain': "[('state', 'in', ['draft', 'sent']), ('amount_total', '>=', 1000)]",
            'amount_field_id': Fields._get('purchase.order', 'amount_total').id,
            'allowed_methods': 'button_cancel',
            'constraint_field_ids': [(6, 0, Fields._get('purchase.order', 'partner_id').ids)],
            'readonly_field_ids': [(6, 0, (Fields._get('purchase.order', 'partner_id') |
                                           Fields._get('purchase.order', self._notes())).ids)],
            'approved_method': 'button_confirm',
            'level_ids': [(0, 0, {'name': 'Purchase manager', 'approver_kind': 'users',
                                  'user_ids': [(6, 0, self.boss.ids)]})],
        }
        data.update(values)
        return self.env['axs.approval.type'].create(data)

    def _notes(self):
        return 'notes' if 'notes' in self.env['purchase.order']._fields else 'note'

    def _order(self, price):
        partner = self.env['res.partner'].create({'name': 'APV Vendor'})
        product = self.env['product.product'].create({'name': 'Desk', 'standard_price': price,
                                                      'supplier_taxes_id': [(6, 0, [])], 'taxes_id': [(6, 0, [])]})
        return self.env['purchase.order'].with_user(self.requester).create({
            'partner_id': partner.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_qty': 1, 'price_unit': price,
                                   'taxes_id' if 'taxes_id' in self.env['purchase.order.line']._fields
                                   else 'tax_ids': [(6, 0, [])]})],
        })

    def test_document_approval_purchase(self):
        approval_type = self._purchase_type()
        binding = self.env['axs.approval.binding'].search([('model_name', '=', 'purchase.order')])
        self.assertTrue(binding.field_id and binding.view_ids and len(binding.action_ids) == 4)
        self.assertIn('button_confirm', binding.header_methods.split(','))
        arch = self._form_arch('purchase.order')
        self.assertIn('o_axs_approval_btn', arch)
        self.assertIn('o_axs_approval_locked', arch)
        small, big = self._order(100), self._order(5000)
        self.assertEqual(small[STATE], 'none')
        self.assertEqual(big[STATE], 'required')
        Type = self.env['axs.approval.type'].with_user(self.requester)
        Type._axs_check_button('purchase.order', 'button_confirm', small.ids)  # no approval needed
        with self.assertRaises(UserError):
            Type._axs_check_button('purchase.order', 'button_confirm', big.ids)
        Type._axs_check_button('purchase.order', 'button_cancel', big.ids)  # always allowed
        Request = self.env['axs.approval.request'].with_user(self.requester)
        action = Request.axs_document_action('request', big.with_user(self.requester))
        request = Request.browse(action['res_id'])
        self.assertEqual(request.res_id, big.id)
        self.assertEqual(request.amount, big.amount_total)
        self.assertEqual(request.partner_id, big.partner_id)
        request.action_submit()
        big.invalidate_recordset() if hasattr(big, 'invalidate_recordset') else big.invalidate_cache()
        self.assertEqual(big.with_user(self.requester)[STATE], 'pending')
        big.invalidate_recordset() if hasattr(big, 'invalidate_recordset') else big.invalidate_cache()
        self.assertEqual(big.with_user(self.boss)[STATE], 'review', 'the field is computed for the reader')
        with self.assertRaises(UserError):
            big.with_user(self.requester).write({'partner_id': self.env['res.partner'].create({'name': 'X'}).id})
        big.with_user(self.requester).write({self._notes(): 'still editable while pending'})
        with self.assertRaises(UserError):
            Request.axs_document_action('request', big.with_user(self.requester))
        Request.with_user(self.boss).axs_document_action('approve', big.with_user(self.boss))
        self.assertEqual(request.state, 'approved')
        self.assertEqual(big.state, 'purchase', 'the button on approval confirmed the order')
        self.assertEqual(big[STATE], 'approved')
        with self.assertRaises(UserError):
            big.with_user(self.requester).write({self._notes(): 'locked after approval'})
        self.assertTrue(big.message_ids.filtered(lambda m: request.name in (m.body or '')))
        self.assertEqual(request.action_open_document()['res_id'], big.id)

    def test_document_refusal_and_record_user(self):
        approval_type = self._purchase_type(approved_method=False, quick_request=True, level_ids=[
            (0, 0, {'name': 'Buyer', 'approver_kind': 'record_user',
                    'record_field_id': self.env['ir.model.fields']._get('purchase.order', 'user_id').id})])
        order = self._order(3000)
        order.user_id = self.cfo
        Request = self.env['axs.approval.request'].with_user(self.requester)
        self.assertFalse(Request.axs_document_action('request', order.with_user(self.requester)), 'submitted at once')
        request = Request.search([('res_model', '=', 'purchase.order'), ('res_id', '=', order.id)])
        self.assertEqual(request.state, 'pending')
        self.assertEqual(request.line_ids.user_id, self.cfo)
        action = Request.with_user(self.cfo).axs_document_action('refuse', order.with_user(self.cfo))
        self.assertEqual(action['res_model'], 'axs.approval.refuse.wizard')
        request.with_user(self.cfo).action_refuse(reason='Wrong vendor')
        order.invalidate_recordset() if hasattr(order, 'invalidate_recordset') else order.invalidate_cache()
        self.assertEqual(order[STATE], 'refused')
        with self.assertRaises(UserError):
            self.env['axs.approval.type'].with_user(self.requester)._axs_check_button(
                'purchase.order', 'button_confirm', order.ids)
        approval_type.lock_actions = False
        self.env['axs.approval.type'].with_user(self.requester)._axs_check_button(
            'purchase.order', 'button_confirm', order.ids)

    def test_document_type_checks_and_removal(self):
        with self.assertRaises(ValidationError):
            self._purchase_type(domain="[('no_such_field', '=', 1)]")
        with self.assertRaises(ValidationError):
            self._purchase_type(approved_method='_private')
        with self.assertRaises(ValidationError):
            self._purchase_type(approved_method='no_such_button')
        approval_type = self._purchase_type()
        self.assertTrue(self.env['ir.model.fields'].search([('model', '=', 'purchase.order'), ('name', '=', STATE)]))
        approval_type.active = False
        self.assertFalse(self.env['axs.approval.binding'].search([('model_name', '=', 'purchase.order')]))
        self.assertFalse(self.env['ir.model.fields'].search([('model', '=', 'purchase.order'), ('name', '=', STATE)]))
        self.assertNotIn('o_axs_approval_btn', self._form_arch('purchase.order'))

    def test_templates(self):
        Wizard = self.env['axs.approval.template.wizard']
        presets = dict(Wizard._selection_preset())
        if 'purchase' not in presets:
            self.skipTest('purchase is not installed')
        for key in presets:
            wizard = Wizard.create({'preset': key, 'min_amount': 2500, 'second_level': True,
                                    'second_user_ids': [(6, 0, self.cfo.ids)], 'second_min_amount': 10000})
            wizard._onchange_preset()
            action = wizard.action_create()
            approval_type = self.env['axs.approval.type'].browse(action['res_id'])
            self.assertEqual(approval_type.target, 'document')
            self.assertEqual(len(approval_type.level_ids), 2)
            self.assertTrue(self.env['axs.approval.binding'].search([('model_name', '=', approval_type.model_name)]))
        order = self._order(3000)
        self.assertEqual(order[STATE], 'required')

    def test_approver_without_document_rights(self):
        approval_type = self._purchase_type()
        outsider = self.env['res.users'].with_context(no_reset_password=True).create({
            'name': 'Outsider', 'login': 'apv_outsider', 'email': 'outsider@example.com', 'company_id': self.env.company.id,
            'company_ids': [(6, 0, self.env.company.ids)],
            _groups_field(self.env): [(6, 0, self.env.ref('base.group_user').ids)]})
        approval_type.level_ids.user_ids = outsider
        order = self._order(4000)
        Request = self.env['axs.approval.request'].with_user(self.requester)
        request = Request.browse(Request.axs_document_action('request', order.with_user(self.requester))['res_id'])
        request.action_submit()
        request.with_user(outsider).action_approve()
        self.assertEqual(order.state, 'purchase', 'the button on approval runs even without purchase rights')
        self.assertEqual(request.state, 'approved')
