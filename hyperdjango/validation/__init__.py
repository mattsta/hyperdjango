# HyperForm/HyperSerializer pull in Django's forms/exceptions compat layer
# (~30ms import time) — an opt-in Django-migration feature, not needed by
# hyperdjango's own native validation path (which every app using models.py
# transitively imports). HyperModel requires Django apps to be ready (it
# inherits models.Model), so it's lazy for a different reason (avoiding
# ImproperlyConfigured errors) but the same __getattr__ mechanism covers
# both cases. PEP 810 lazy imports: each module is imported the first time
# its name is used, never at package init.


lazy from hyperdjango.validation.forms import HyperForm
lazy from hyperdjango.validation.model_validation import HyperModel
lazy from hyperdjango.validation.serializers import HyperSerializer

__all__ = ["HyperForm", "HyperSerializer", "HyperModel"]
