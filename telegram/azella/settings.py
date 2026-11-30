"""Settings validation: configurable only by owner through bot handlers."""
DEFAULTS = {'block_duplicates':'false','daily_media_limit':'2','auto_publish':'false','auto_delete':'false','admin_notifications':'true','moderation':'true','safe_auto_publish':'false','ai_enabled':'false','antispam_enabled':'false','catalog_enrichment':'false'}

from azella.features import FLAGS
DEFAULTS.update({name+'_enabled':'false' for name in FLAGS})
DEFAULTS.update({'ai_monthly_budget_microusd':'0','ai_warning_low':'50','ai_warning_high':'80','ai_paid_enabled':'false','ai_daily_budget_microusd':'0',
                 'ai_input_microusd_per_million':'0','ai_output_microusd_per_million':'0',
                 'ai_user_daily_limit':'5','ai_global_daily_limit':'20'})


def valid_setting(key, value):
    if key not in DEFAULTS: return False
    if key in ('ai_monthly_budget_microusd','ai_daily_budget_microusd','ai_input_microusd_per_million','ai_output_microusd_per_million'):
        return value.isascii() and value.isdecimal() and len(value)<=10 and 0<=int(value)<=1000000000
    if key in ('ai_warning_low','ai_warning_high'):return value.isascii() and value.isdecimal() and 1<=int(value)<=100
    if key == 'ai_user_daily_limit': return value.isascii() and value.isdecimal() and 1<=int(value)<=100
    if key == 'ai_global_daily_limit': return value.isascii() and value.isdecimal() and 1<=int(value)<=1000
    if key == 'daily_media_limit': return value.isdecimal() and 0 <= int(value) <= 20
    return value in ('true','false')
