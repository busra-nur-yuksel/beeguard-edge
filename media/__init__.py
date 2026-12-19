"""Event photos and short videos (Stage 5E).

Frames come from the vision worker (the camera's single owner) through a
non-blocking hand-off; the media thread compresses them into a bounded ring
buffer, picks the sharpest qualifying photo and feeds an ffmpeg child process
for H.264/MP4 clips. Nothing here ever blocks or raises into the control loop.
"""
