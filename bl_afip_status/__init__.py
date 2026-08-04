from . import models


def post_init_hook(env):
    env["bl.afip.status"]._ensure_statuses()
