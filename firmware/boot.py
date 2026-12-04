"""Keep the CC1101 deselected until the host starts the command service."""
from machine import Pin
Pin(5, Pin.OUT, value=1)
