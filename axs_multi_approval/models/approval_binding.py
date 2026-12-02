"""The approval bar shown on the forms of documents that use approval types.

For each model with approval types, this module adds:
- a non-stored field ``x_axs_approval_state`` computed from the approval requests;
- four server actions used by the buttons of the bar (request, approve, refuse, open);
- an inherited view on each main form of the model with the bar, the banners, the locks of fields after
  approval or while pending, and a marker that hides the other header buttons while the document is locked.
Everything is rebuilt when approval types change and after modules are installed or updated.
"""
import ast
import logging

from lxml import etree

from odoo import api, fields, models, release

_logger = logging.getLogger(__name__)

STATE_FIELD = 'x_axs_approval_state'
LOCKED_STATES = ('required', 'pending', 'review', 'refused')
ACTIONS = {
    'request': 'Request Approval',
    'approve': 'Approve',
    'refuse': 'Refuse',
    'open': 'Approval',
}
COMPUTE = "self.env['axs.approval.request'].sudo().axs_compute_document_state(self)"


def _major():
    return release.version_info[0]


class _Rollback(Exception):
    pass


def _invalidate(env):
    if hasattr(env, 'invalidate_all'):
        env.invalidate_all()
    else:
        env.cache.invalidate()


def _same(arch_a, arch_b):
    try:
        parser = etree.XMLParser(remove_blank_text=True)
        return etree.tostring(etree.fromstring(arch_a, parser)) == etree.tostring(etree.fromstring(arch_b, parser))
    except (etree.XMLSyntaxError, ValueError, TypeError):
        return False


class AxsApprovalBinding(models.Model):
    _name = 'axs.approval.binding'
    _description = 'Approval Bar of a Model'

    model_name = fields.Char(required=True, index=True)
    field_id = fields.Many2one('ir.model.fields', ondelete='set null')
    view_ids = fields.Many2many('ir.ui.view', string='Views')
    action_ids = fields.Many2many('ir.actions.server', string='Server Actions')
    header_methods = fields.Char(help='Buttons of the document headers, refused while the document is locked.')

    _model_unique = models.Constraint(
        'UNIQUE(model_name)',
        'One approval bar per model.',
    )

    # ---------------------------------------------------------------- removal
    def _axs_remove(self):
        for binding in self:
            binding.view_ids.exists().unlink()
            binding.action_ids.exists().unlink()
            field = binding.field_id.exists() or self.env['ir.model.fields'].search(
                [('model', '=', binding.model_name), ('name', '=', STATE_FIELD)])
            binding.unlink()
            if field:
                field.with_context(_force_unlink=True).unlink()
                from .approval_type import clear_approval_cache
                clear_approval_cache(self.env, 'stable')

    # ---------------------------------------------------------------- build
    @api.model
    def _axs_build(self, model):
        binding = self.search([('model_name', '=', model)], limit=1) or self.create({'model_name': model})
        field = self.env['ir.model.fields'].search([('model', '=', model), ('name', '=', STATE_FIELD)], limit=1)
        if not field:
            if not self.env.registry.ready:
                return binding  # created by the next sync, once the registry is loaded
            field = self.env['ir.model.fields'].create({
                'name': STATE_FIELD,
                'model_id': self.env['ir.model']._get(model).id,
                'field_description': 'Approval Status',
                'ttype': 'char',
                'store': False,
                'readonly': True,
                'copied': False,
                'compute': COMPUTE,
            })
        actions = binding._axs_actions(model)
        values = {'field_id': field.id}
        if set(actions.ids) != set(binding.action_ids.ids):
            values['action_ids'] = [(6, 0, actions.ids)]
        binding.write(values)
        binding._axs_views(model, actions)
        return binding

    def _axs_actions(self, model):
        Action = self.env['ir.actions.server']
        model_id = self.env['ir.model']._get(model).id
        result = Action
        existing = {a.name: a for a in self.action_ids.exists()}
        for kind, label in ACTIONS.items():
            name = 'Approvals: %s' % label
            code = "action = env['axs.approval.request'].axs_document_action('%s', records)" % kind
            action = existing.get(name)
            if action and action.model_id.id == model_id:
                if action.code != code:
                    action.code = code
            else:
                action = Action.create({'name': name, 'model_id': model_id, 'state': 'code', 'code': code})
            # approvers may have no write access on the document: the action checks the approver itself
            group = self.env.ref('axs_multi_approval.group_approval_user')
            groups_field = 'group_ids' if 'group_ids' in Action._fields else 'groups_id'
            if action[groups_field] != group:
                action[groups_field] = [(6, 0, group.ids)]
            result |= action
        return result

    def _axs_views(self, model, actions):
        config = self.env['axs.approval.type']._axs_config().get(model, [])
        types = self.env['axs.approval.type'].browse([c['id'] for c in config])
        lock = any(types.mapped('lock_actions'))
        allowed = sorted({name for t in types for name in t._axs_allowed_methods()})
        constraint = sorted(set(types.mapped('constraint_field_ids.name')))
        readonly = sorted(set(types.mapped('readonly_field_ids.name')))
        action_ids = {kind: action.id for kind, action in zip(ACTIONS, actions)}
        primaries = self.env['ir.ui.view'].search(
            [('model', '=', model), ('type', '=', 'form'), ('mode', '=', 'primary'), ('inherit_id', '=', False)])
        current = {v.inherit_id.id: v for v in self.view_ids.exists()}
        keep = self.env['ir.ui.view']
        header_methods = set()
        for primary in primaries:
            mine = current.get(primary.id)
            base = self._axs_base_arch(primary, mine)
            if base is None:
                continue
            header_methods |= {b.get('name') for b in base.xpath('//header//button[@type="object"]') if b.get('name')}
            options = [
                dict(readonly_fields=True, allowed=True),
                dict(readonly_fields=False, allowed=False),
            ]
            for option in options:
                arch = self._axs_arch(model, base, action_ids, lock, allowed if option['allowed'] else [],
                                      constraint if option['readonly_fields'] else [],
                                      readonly if option['readonly_fields'] else [])
                if mine and _same(mine.arch_db, arch):
                    keep |= mine
                    break
                try:
                    with self.env.cr.savepoint():
                        if mine:
                            mine.write({'arch': arch})
                            view = mine
                        else:
                            view = self.env['ir.ui.view'].create({
                                'name': 'axs.approval.%s.%s' % (model, primary.id),
                                'model': model,
                                'inherit_id': primary.id,
                                'mode': 'extension',
                                'priority': 1000,
                                'arch': arch,
                            })
                    keep |= view
                    break
                except Exception as error:  # noqa: BLE001  a form that cannot take the full bar gets the simple one
                    _logger.warning('Approval bar on view %s (%s) refused: %s', primary.xml_id or primary.id,
                                    model, error)
        (self.view_ids.exists() - keep).unlink()
        self.write({'view_ids': [(6, 0, keep.ids)], 'header_methods': ','.join(sorted(header_methods))})

    def _axs_base_arch(self, primary, mine):
        """Combined form of the view without our own extension (computed in a savepoint rolled back)."""
        result = []
        try:
            with self.env.cr.savepoint():
                if mine:
                    mine.write({'active': False})
                arch = primary._get_combined_arch()
                if isinstance(arch, (str, bytes)):
                    arch = etree.fromstring(arch)
                result.append(arch)
                raise _Rollback()
        except _Rollback:
            pass
        except Exception as error:  # noqa: BLE001  broken third-party views are skipped
            _logger.warning('Approval bar skipped on view %s: %s', primary.id, error)
        _invalidate(self.env)
        return result[0] if result else None

    # ---------------------------------------------------------------- arch
    def _axs_arch(self, model, base, action_ids, lock, allowed, constraint, readonly):
        legacy = _major() <= 16
        Model = self.env[model]

        def cond(states, negate=False):
            """``invisible`` (or Odoo 16 ``attrs``) shown only in these states."""
            states = list(states)
            if legacy:
                operator = 'in' if negate else 'not in'
                return {'attrs': "{'invisible': [('%s', '%s', %s)]}" % (STATE_FIELD, operator, states)}
            operator = 'in' if negate else 'not in'
            return {'invisible': '%s %s %s' % (STATE_FIELD, operator, tuple(states) if len(states) > 1
                                                else "('%s',)" % states[0])}

        root = etree.Element('data')
        header = base.find('.//header')
        if header is not None:
            target = etree.SubElement(root, 'xpath', expr='//header', position='inside')
            bar = target
        else:
            target = etree.SubElement(root, 'xpath', expr='//form/*[1]', position='before')
            bar = etree.SubElement(target, 'header')
        etree.SubElement(bar, 'field', name=STATE_FIELD, invisible='1')
        buttons = [
            ('request', 'Request Approval', 'btn-primary', ('required', 'refused')),
            ('approve', 'Approve', 'btn-primary', ('review',)),
            ('refuse', 'Refuse', 'btn-secondary', ('review',)),
            ('open', 'Approval', 'btn-secondary', ('pending', 'review', 'approved', 'refused')),
        ]
        for kind, label, css, states in buttons:
            attrs = {'name': str(action_ids[kind]), 'type': 'action', 'string': label,
                     'class': '%s o_axs_approval_btn o_axs_approval_%s' % (css, kind)}
            attrs.update(cond(states))
            etree.SubElement(bar, 'button', **attrs)

        banners = [
            ('required', 'alert-warning', lock, 'This document needs approval before it can go further. '
                                                'Press Request Approval.'),
            ('refused', 'alert-danger', lock, 'The approval was refused. Update the document if needed and '
                                              'request approval again.'),
            ('pending', 'alert-info', lock, 'Waiting for approval. The document is locked until the approvers '
                                            'answer.'),
            ('review', 'alert-info', lock, 'This document is waiting for your approval.'),
            ('approved', 'alert-success', False, 'Approved.'),
        ]
        if base.find('.//sheet') is not None:
            holder = etree.SubElement(root, 'xpath', expr='//sheet', position='before')
        else:
            holder = etree.SubElement(root, 'xpath', expr='//header', position='after') if header is not None \
                else target
        for state, css, locked, text in banners:
            classes = 'alert %s mb-0 o_axs_approval_banner o_axs_approval_banner_%s' % (css, state)
            if locked:
                classes += ' o_axs_approval_locked'
            attrs = {'class': classes, 'role': 'alert'}
            attrs.update(cond((state,)))
            div = etree.SubElement(holder, 'div', **attrs)
            div.text = text

        # buttons that stay available while the document is locked
        for name in allowed:
            count = len(base.xpath('//header//button[@name="%s"]' % name))
            for index in range(1, count + 1):
                node = etree.SubElement(root, 'xpath', expr='(//header//button[@name="%s"])[%d]' % (name, index),
                                        position='attributes')
                etree.SubElement(node, 'attribute', name='class', add='o_axs_approval_btn', separator=' ')

        # locked fields
        for fname, states in [(f, ('pending', 'review')) for f in constraint] + \
                             [(f, ('approved',)) for f in readonly if f not in constraint]:
            field = Model._fields.get(fname)
            nodes = base.xpath('//field[@name="%s"][not(ancestor::field)]' % fname)
            if not field or not nodes or (field.readonly and not getattr(field, 'states', None)):
                continue
            node = nodes[0]
            expr = '//field[@name="%s"][not(ancestor::field)]' % fname
            xpath = etree.SubElement(root, 'xpath', expr=expr, position='attributes')
            if legacy:
                value = self._axs_attrs16(node, field, states)
                if value is None:
                    root.remove(xpath)
                    continue
                etree.SubElement(xpath, 'attribute', name='attrs').text = value
            else:
                old = (node.get('readonly') or '').strip()
                if old in ('1', 'True', 'true'):
                    root.remove(xpath)
                    continue
                new = '%s in %s' % (STATE_FIELD, tuple(states) if len(states) > 1 else "('%s',)" % states[0])
                if old and old not in ('0', 'False', 'false'):
                    new = '(%s) or %s' % (old, new)
                etree.SubElement(xpath, 'attribute', name='readonly').text = new
        return etree.tostring(root, encoding='unicode', pretty_print=True)

    def _axs_attrs16(self, node, field, states):
        """Odoo 16: merge our readonly condition with the attrs and the field states already there."""
        try:
            attrs = ast.literal_eval(node.get('attrs') or '{}')
        except (ValueError, SyntaxError):
            return None
        if not isinstance(attrs, dict):
            return None
        ours = [(STATE_FIELD, 'in', list(states))]
        current = attrs.get('readonly')
        domains = [ours]
        if current is True or current == 1:
            return None
        if isinstance(current, list) and current:
            domains.append(current)
        readonly_states = [state for state, rules in (getattr(field, 'states', None) or {}).items()
                           if ('readonly', True) in rules]
        writable_states = [state for state, rules in (getattr(field, 'states', None) or {}).items()
                           if ('readonly', False) in rules]
        if field.readonly and writable_states and 'state' in self.env[field.model_name]._fields:
            domains.append([('state', 'not in', writable_states)])
        elif readonly_states and 'state' in self.env[field.model_name]._fields:
            domains.append([('state', 'in', readonly_states)])
        merged = []
        for domain in domains[1:]:
            merged.append('|')
        for domain in domains:
            merged.extend(domain)
        attrs['readonly'] = merged
        return repr(attrs)
