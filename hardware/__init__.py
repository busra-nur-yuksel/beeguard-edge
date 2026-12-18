"""BeeGuard hardware layer (PIR, relays, projector, siren, pan-tilt servos).

Importing this package never touches GPIO or I2C. Real backends are only
created by :func:`hardware.factory.build_hardware` when the configuration
explicitly selects them.
"""
