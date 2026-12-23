from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0022_engineerwithdrawrequest'),
    ]

    operations = [
        migrations.AlterField(
            model_name='userprofile',
            name='role',
            field=models.CharField(
                choices=[
                    ('developer', 'ডেভেলপার (Developer - Full Access & Invoice Edit/Delete)'),
                    ('admin', 'অ্যাডমিন (Admin - All Operations Except Invoice Edit/Delete)'),
                    ('manager', 'ম্যানেজার (Manager - Full Operations Except Admin Settings)'),
                    ('viewer', 'ভিউয়ার (Viewer - View Only)'),
                    ('customer', 'গ্রাহক (Customer Portal - Read Only)'),
                    ('engineer', 'ইঞ্জিনিয়ার (Engineer Portal - Read Only)'),
                ],
                default='viewer',
                max_length=20,
            ),
        ),
    ]
