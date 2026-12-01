{
    'name': 'Multi-Level Approvals Pro | Approval Workflows for Any Document',
    'version': '17.0.1.0.0',
    'summary': 'Multi-level approvals for purchase orders, sales, invoices, payments, transfers and any other '
               'document, plus stand-alone approval requests, with locking, delegation and reminders.',
    'description': 'Approval workflows with levels, approvers by user, group, manager, coach, department manager '
                   'or document field, amount thresholds, document locking, delegation, reminders and reports.',
    'category': 'Productivity',
    'author': 'AXSync',
    'website': 'https://axsync.com',
    'support': 'hunain@axsync.com',
    'license': 'OPL-1',
    'price': 80.0,
    'currency': 'USD',
    'depends': ['mail', 'hr'],
    'data': [
        'security/approval_security.xml',
        'security/ir.model.access.csv',
        'data/approval_data.xml',
        'views/approval_type_views.xml',
        'views/approval_request_views.xml',
        'views/approval_delegation_views.xml',
        'wizard/approval_wizard_views.xml',
        'report/approval_report.xml',
        'views/approval_menus.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'axs_multi_approval/static/src/scss/approval.scss',
        ],
    },
    'images': ['static/description/banner.png'],
    'post_init_hook': 'post_init_hook',
    'uninstall_hook': 'uninstall_hook',
    'application': True,
    'installable': True,
}
