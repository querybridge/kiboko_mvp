from django.contrib import admin
from strategy.models import Project, ProjectComment, AnnualGoals, Objective, Metric, KPI, Measure
from project.models import Action, ActionComment
from business_unit.models import Department, BusinessUnit, Organization, Company, CompanyMembership
from app.models import MetricRecommendation


@admin.register(MetricRecommendation)
class MetricRecommendationAdmin(admin.ModelAdmin):
    list_display = ('metric', 'direction', 'order', 'text', 'active')
    list_filter = ('metric', 'direction', 'active')
    list_editable = ('order', 'active')
    search_fields = ('text',)
    ordering = ('metric', 'direction', 'order')


# Register your models here.

admin.site.register(Objective)
admin.site.register(Project)
admin.site.register(ProjectComment)
admin.site.register(AnnualGoals)
admin.site.register(Metric)
admin.site.register(KPI)
admin.site.register(Measure)
admin.site.register(Action)
admin.site.register(ActionComment)
admin.site.register(Department)
admin.site.register(BusinessUnit)
# Organization is registered with a richer admin (pause/resume/cancel) in
# business_unit/admin.py.


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    """Staff see at a glance which companies run on generated sample data."""
    list_display = ('name', 'slug', 'organization', 'sample_data', 'show_sample_banner')
    list_filter = ('sample_data', 'show_sample_banner')
    search_fields = ('name', 'slug')


admin.site.register(CompanyMembership)
