.. _migrating_0_4_0:

Migrating to 0.4.0
==================

0.4.0 writes two files per mission instead of one. Reconvert your missions.

``<id>.nc``
   The OG1 file. It holds the variables listed in ``config/OG1_file_variables.yaml``: each
   variable with a vocabulary link except those that follow from others (``DENSITY``,
   ``SIGMA_T``, ``SIGTHETA``, ``THETA``, ``SOUND_VELOCITY``, ``PSAL_RAW``), the OG1-mandatory
   variables, the GPS fix times, the gliderflightOG1 inputs and the ``_QC`` flag of each.
``<id>_full.nc``
   Every variable, as ``<id>.nc`` held before 0.4.0. The conversion record is
   ``<id>_full_conversion.json``, and the report pages are named after this file
   (``<id>_full_conversion.html`` and so on).

Code that reads a basestation variable passed through under its own name (``log_*``,
``gc_*``, ``eng_*``, ``sg_cal_*`` and the like) reads ``<id>_full.nc``. The names in
``<id>_full.nc`` change to upper case in 0.5.0; do not rely on the lower-case names.

The RBR coda's ``compensated_O2`` and ``uncompensated_O2`` are written as ``DOXY`` and
``MOLAR_DOXY``, and the RBR tridente's ``bb700`` as ``BETA700``; each ``comment`` says the name
was chosen from the units and the basestation comment.

``process --files og1`` (``files="og1"`` in :func:`seagliderOG1.process`) writes the OG1 file
alone, ``--files full`` the full file alone. ``seagliderOG1 report`` takes the full file.
