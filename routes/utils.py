import utilities.settings as _settings


def is_user_system_enabled():
    enable_user_system = _settings.get_setting('UI Settings', 'enable_user_system', False)
    return enable_user_system