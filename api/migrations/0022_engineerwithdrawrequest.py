from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0021_alter_userprofile_role'),
    ]

    operations = [
        migrations.CreateModel(
            name='EngineerWithdrawRequest',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('amount', models.DecimalField(decimal_places=2, max_digits=12)),
                ('payout_channel', models.CharField(choices=[('mfs', 'মোবাইল ব্যাংকিং (MFS)'), ('bank', 'ব্যাংক ট্রান্সফার (Bank)')], default='mfs', max_length=20)),
                ('mfs_provider', models.CharField(blank=True, choices=[('', 'নেই'), ('bkash', 'বিকাশ (bKash)'), ('nagad', 'নগদ (Nagad)'), ('rocket', 'রকেট (Rocket)'), ('upay', 'উপায় (Upay)')], default='', max_length=20)),
                ('mfs_number', models.CharField(blank=True, default='', max_length=30)),
                ('bank_name', models.CharField(blank=True, default='', max_length=150)),
                ('bank_branch', models.CharField(blank=True, default='', max_length=150)),
                ('bank_account_name', models.CharField(blank=True, default='', max_length=150)),
                ('bank_account_number', models.CharField(blank=True, default='', max_length=100)),
                ('routing_number', models.CharField(blank=True, default='', max_length=50)),
                ('note', models.TextField(blank=True, default='')),
                ('status', models.CharField(choices=[('pending', 'অপেক্ষমাণ'), ('paid', 'পরিশোধিত'), ('rejected', 'বাতিল')], db_index=True, default='pending', max_length=20)),
                ('admin_note', models.TextField(blank=True, default='')),
                ('created_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('processed_at', models.DateTimeField(blank=True, null=True)),
                ('paid_transaction', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='fulfilled_withdraw_requests', to='api.transaction')),
                ('party', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='withdraw_requests', to='api.party')),
            ],
            options={
                'ordering': ['-created_at', '-id'],
            },
        ),
    ]
