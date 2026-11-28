"""Shared backend refusal type, including when the viewer runs with python -m."""


class SettingsRefusal(Exception):
    def __init__(self, status):
        self.status = status
