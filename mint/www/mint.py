import frappe
import json
import frappe.sessions

from frappe import _

no_cache = 1

# Characters that could end the inline <script> block or confuse the HTML parser.
# They are written as JSON unicode escapes, which JSON.parse turns back into the same text.
HTML_UNSAFE_JSON_CHARS = {
    "<": "\\u003c",
    ">": "\\u003e",
    "&": "\\u0026",
    "\u2028": "\\u2028",
    "\u2029": "\\u2029",
}

def get_context(context):
    csrf_token = frappe.sessions.get_csrf_token()
    frappe.db.commit()

    context = frappe._dict()
    context.boot = get_boot()
    context.csrf_token = csrf_token
    context.build_version = frappe.utils.get_build_version()

    return context

@frappe.whitelist(methods=['GET'])
def get_context_for_dev():
	if not frappe.conf.developer_mode:
		frappe.throw(_('This method is only meant for developer mode'))
	return json.loads(get_boot())

def get_boot():
    try:
        boot = frappe.sessions.get()
    except Exception as e:
        raise frappe.SessionBootFailed from e
    
    boot_json = frappe.as_json(boot, indent=None, separators=(",", ":"))
    for char, escaped in HTML_UNSAFE_JSON_CHARS.items():
        boot_json = boot_json.replace(char, escaped)
    boot_json = json.dumps(boot_json)

    return boot_json