"""Business process intelligence: actors, end-to-end processes, business states and transitions.

Only models live at package level; engines are imported from their modules (``business.process``) so that importing
the models never pulls in the repository (no import cycle with ``knowledge``)."""
