"""Keep test reports visible while management command errors stay private."""

import sys

from django.test.runner import DiscoverRunner


class TestRunner(DiscoverRunner):
    def get_test_runner_kwargs(self):
        return {**super().get_test_runner_kwargs(), "stream": sys.__stderr__}
