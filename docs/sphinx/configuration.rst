
.. _configuration-file:

Configuration
=============

`gort`'s configuration is stored in a file shipped with the package in ``etc/lvmgort.yml``. The contents of the default configuration are shown below.

Currently the only way to override the configuration file is to define an environment variable ``$GORT_CONFIG_FILE`` pointing to a different YAML file with the configuration to load. Then exit your Python interpreter and reimport ``gort``.

Calibrations schedule
---------------------

The calibrations that the Overwatcher takes every night are defined in ``etc/calibrations.yaml``. To use a different file, set its path in the configuration file ::

    overwatcher:
      calibrations_file: /path/to/calibrations.yaml

This file replaces the default one, they are not merged, so it must include all the calibrations. It is read again at the beginning of each SJD, but changing the path requires restarting the Overwatcher. If the file does not exist or is not valid, an error is logged and the schedule is not updated.

The arguments of the recipes are defined in ``extra_args``. For example, to take twilight flats at a list of mechanical angles of the k-mirrors, one per night, and then go back to increasing the position angle ::

    - name: twilight_flats_sunset
      recipe: twilight_flats
      ...
      extra_args:
        pa: 'auto'
        km_angles: [-128.8, -113.8, -98.8, 96.2, 111.2, 126.2]

Configuration file
------------------

.. literalinclude :: ../../src/gort/etc/lvmgort.yml
   :language: yaml
