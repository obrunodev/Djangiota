from django import template
from django.http import QueryDict

register = template.Library()


@register.simple_tag(takes_context=True)
def url_replace(context, **kwargs):
    """Atualiza parâmetros da querystring preservando todos os filtros ativos."""
    request = context.get('request')
    query = request.GET.copy() if request is not None else QueryDict(mutable=True)
    for key, value in kwargs.items():
        if value is None or value == '':
            query.pop(key, None)
        else:
            query[key] = str(value)
    return query.urlencode()
