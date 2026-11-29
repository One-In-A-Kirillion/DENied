# DENied

basically a home alert system. think adt, but student-made
and not stealing all ur money

this is nirvan's doc for writing notes as i try to understand
the repo and figure out what needs to be done



1. make states.py with the enums
    - State: Disarmed, Armed, Verifying, Cooldown, Alert
    - Event: Scheduled Arm, Scheduled Disarm, RFID Scan, Trip, Confirm, Clear, Timeout

2. making the AlarmSystem
    - constructor: event queue and startup state
    - inputs put events in the queue and the state handlers read them
    - `wait_for_event()` waits until something happens. give it a timeout
      for verifying, alert, and cooldown
    - `get_event()` updates `should_arm` when the schedule starts/ends or
      someone scans their card

3. writing the state handlers
    - arm/disarm on schedule or rfid scan
    - thermal trip starts verification. camera confirm sets off the alert
    - alert sends an image, then goes into cooldown
    - `idle_state()` goes back to armed or disarmed based on `should_arm`

4. stuff to check once the other parts are ready
    - removed `clear_events` bc it could eat a scan or schedule event
    - only add a camera/thermal flush if old events can carry over
    - pick one rfid path so each authorized scan only queues one event

lock in gng