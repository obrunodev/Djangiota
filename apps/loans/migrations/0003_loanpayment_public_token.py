import secrets

from django.db import migrations, models

import apps.loans.models


def populate_public_tokens(apps, schema_editor):
    LoanPayment = apps.get_model('loans', 'LoanPayment')
    for payment in LoanPayment.objects.all():
        payment.public_token = secrets.token_urlsafe(24)
        payment.save(update_fields=['public_token'])


class Migration(migrations.Migration):
    dependencies = [
        ('loans', '0002_alter_loan_options_alter_loanpayment_options_and_more'),
    ]

    operations = [
        migrations.AddField(
            model_name='loanpayment',
            name='public_token',
            field=models.CharField(
                editable=False,
                help_text='Token criptográfico não enumerável para envio seguro ao cliente.',
                max_length=64,
                null=True,
                verbose_name='Token de acesso público',
            ),
        ),
        migrations.RunPython(populate_public_tokens, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='loanpayment',
            name='public_token',
            field=models.CharField(
                default=apps.loans.models.generate_public_token,
                editable=False,
                help_text='Token criptográfico não enumerável para envio seguro ao cliente.',
                max_length=64,
                unique=True,
                verbose_name='Token de acesso público',
            ),
        ),
    ]
