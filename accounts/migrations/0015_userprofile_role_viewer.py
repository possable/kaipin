from django.db import migrations, models


def flag_to_viewer_role(apps, schema_editor):
    """把之前「可查看所有项目」勾选过的人迁到新的「查看」角色。"""
    UserProfile = apps.get_model('accounts', 'UserProfile')
    UserProfile.objects.filter(
        can_view_all_products=True,
    ).exclude(role='admin').update(role='viewer')


def viewer_role_to_flag(apps, schema_editor):
    UserProfile = apps.get_model('accounts', 'UserProfile')
    UserProfile.objects.filter(role='viewer').update(can_view_all_products=True)


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0014_userprofile_can_view_all_products'),
    ]

    operations = [
        migrations.AlterField(
            model_name='userprofile',
            name='role',
            field=models.CharField(
                choices=[('admin', '管理员'), ('member', '普通成员'), ('viewer', '查看')],
                default='member', max_length=10, verbose_name='角色',
            ),
        ),
        migrations.RunPython(flag_to_viewer_role, viewer_role_to_flag),
        migrations.RemoveField(
            model_name='userprofile',
            name='can_view_all_products',
        ),
    ]
