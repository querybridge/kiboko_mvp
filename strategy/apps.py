from django.apps import AppConfig


class StrategyConfig(AppConfig):
    name = 'strategy'

    def ready(self):
        from django.db.models.signals import post_save
        from business_unit.models import Company

        def company_created(sender, instance, created, raw=False, **kwargs):
            # New companies start with the default objectives (skipped for fixture loads).
            if created and not raw:
                from strategy.models import seed_default_objectives
                seed_default_objectives(instance)

        # weak=False: company_created is local to ready(), so a weak reference
        # would leave it alive only by accident of whatever else holds it.
        post_save.connect(company_created, sender=Company, weak=False,
                          dispatch_uid='strategy.company_default_objectives')
