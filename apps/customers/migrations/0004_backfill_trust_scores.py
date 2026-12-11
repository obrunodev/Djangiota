from django.db import migrations


def backfill_trust_scores(apps, schema_editor):
    Debtor = apps.get_model('customers', 'Debtor')
    mapping = {
        'low': (300, 'attention'),
        'medium': (500, 'reliable'),
        'high': (750, 'good_payer'),
    }
    for debtor in Debtor.objects.all():
        score, tier = mapping.get(debtor.trust_level, (500, 'reliable'))
        debtor.trust_score = score
        debtor.trust_tier = tier
        debtor.save(update_fields=['trust_score', 'trust_tier'])


class Migration(migrations.Migration):
    dependencies = [
        ('customers', '0003_debtor_trust_score_debtor_trust_tier_and_more'),
    ]

    operations = [
        migrations.RunPython(backfill_trust_scores, migrations.RunPython.noop),
    ]
