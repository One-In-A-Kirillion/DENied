# DENied

basically a home alert system. think adt, but student-made
and not stealing all ur money

this is nirvan's doc for writing notes as i try to understand
the repo and figure out what needs to be done



1. make states.py with the enums
    - State: Disarmed, Armed, Verifying, Cooldown, Alert
    - Event: Night, Day, RFID, Trip, Confirmed, Cleared, Timeout

2. making the AlarmSystem
    - constructor: event queue and startup state
    - wait_event(timeout) to wait until an event is received
        for a certain amount of time (ie. multiple control events needed)
    - clear_events to empty queue on state change
    - get_event as wrapper to determine if event
    