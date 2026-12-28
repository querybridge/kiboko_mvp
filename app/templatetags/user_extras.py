from django import template

register = template.Library()


@register.filter
def before_at(value):
    """Everything before '@' — the local-part of an email-style username."""
    return str(value or '').split('@')[0]


@register.filter
def score100(value):
    """Display a 0-10 priority score on a 0-100 scale, no decimals (5.2 -> 52)."""
    try:
        return int(round(float(value) * 10))
    except (TypeError, ValueError):
        return 0


# Characters that could end a <script> block or start markup inside one, as
# Django's json_script escapes them; JSON stays valid (they only occur in strings).
_SCRIPT_JSON_ESCAPES = {ord('<'): '\\u003C', ord('>'): '\\u003E', ord('&'): '\\u0026',
                        0x2028: '\\u2028', 0x2029: '\\u2029'}


@register.filter
def script_json(value):
    """Already-serialized JSON made safe to embed in a <script>: a name such as
    "</script><script>..." can't close the tag."""
    from django.utils.safestring import mark_safe
    return mark_safe(str(value).translate(_SCRIPT_JSON_ESCAPES))
