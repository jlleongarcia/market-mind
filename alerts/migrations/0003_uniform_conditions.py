"""
Every condition now has the same shape: `metric operator target`, where the
target is a number or another metric ± an offset (absolute or %).

- Rewrites the two old "X vs Y (%)" metrics into that shape, with identical
  results:  yield_vs_5y_avg op X   →  yield op avg_yield_5y + X%
            price_vs_avg_cost op X →  price op avg_cost + X%
- Replaces the built-in "payout above 100%" warning with an ordinary rule,
  created for every user who had the warning on, unless they already have a
  rule on payout ratio or FCF payout ratio.
"""
from decimal import Decimal

from django.db import migrations, models

RELATIVE_METRICS = {
    'yield_vs_5y_avg': ('yield', 'avg_yield_5y'),
    'price_vs_avg_cost': ('price', 'avg_cost'),
}


def convert_relative_metrics(apps, schema_editor):
    AlertCondition = apps.get_model('alerts', 'AlertCondition')
    for old, (metric, compare) in RELATIVE_METRICS.items():
        AlertCondition.objects.filter(metric=old).update(
            metric=metric, compare_metric=compare, offset_unit='pct'
        )


def payout_warning_to_rule(apps, schema_editor):
    User = apps.get_model('auth', 'User')
    AlertRule = apps.get_model('alerts', 'AlertRule')
    AlertCondition = apps.get_model('alerts', 'AlertCondition')
    AlertState = apps.get_model('alerts', 'AlertState')
    NotificationSettings = apps.get_model('alerts', 'NotificationSettings')

    disabled = set(NotificationSettings.objects.filter(warn_payout=False).values_list('user_id', flat=True))
    covered = set(
        AlertCondition.objects.filter(metric__in=['payout_ratio', 'fcf_payout_ratio'])
        .values_list('rule__user_id', flat=True)
    )
    for user in User.objects.exclude(id__in=disabled | covered):
        rule = AlertRule.objects.create(
            user=user, name='Dividend not covered (payout above 100%)',
            scope='PORTFOLIO', match='ANY', cooldown_days=30,
        )
        for metric in ('payout_ratio', 'fcf_payout_ratio'):
            AlertCondition.objects.create(rule=rule, metric=metric, operator='gt', value=Decimal('100'))

    AlertState.objects.filter(key__startswith='warn:').delete()


class Migration(migrations.Migration):

    dependencies = [
        ('alerts', '0002_alertcondition_compare_metric'),
    ]

    operations = [
        migrations.AddField(
            model_name='alertcondition',
            name='offset_unit',
            field=models.CharField(choices=[('abs', "in the metric's own unit"), ('pct', '% of the compared metric')], default='abs', max_length=3),
        ),
        migrations.RunPython(convert_relative_metrics, migrations.RunPython.noop),
        migrations.RunPython(payout_warning_to_rule, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name='notificationsettings',
            name='warn_payout',
        ),
    ]
