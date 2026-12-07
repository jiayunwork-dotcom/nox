Command-line usage
==================

Invocation
----------

Nox is normally invoked on the command line:

.. code-block:: console

    nox


You can also invoke Nox via the Python interpreter:

.. code-block:: console

    python3 -m nox


Listing available sessions
--------------------------

To list all available sessions, including parametrized sessions:


.. code-block:: console

    nox -l
    nox --list
    nox --list-sessions

If you'd like to use the output in later processing, you can add ``--json`` to
get json output for the selected session. Fields include ``session`` (pretty
name), ``name``, ``description``, ``python`` (null if not specified), ``tags``,
and ``call_spec`` (for parametrized sessions).


.. _session_execution_order:

Running all sessions
--------------------

You can run every session by just executing ``nox`` without any arguments:

.. code-block:: console

    nox

The order that sessions are executed is the order that they appear in the Noxfile.


.. _opt-sessions-pythons-and-keywords:

Specifying one or more sessions
-------------------------------

By default Nox will run all sessions defined in the Noxfile. However, you can choose to run a particular set of them using ``--session``, ``-s``, or ``-e``:

.. tabs::

   .. code-tab:: console CLI options

         nox --session tests
         nox -s lint tests
         nox -e lint

   .. code-tab:: console Environment variables

         NOXSESSION=tests nox
         NOXSESSION=lint nox
         NOXSESSION=lint,tests nox

Nox will run these sessions in the same order they are specified.

If you have a :ref:`configured session's virtualenv <virtualenv config>`, you can choose to run only sessions with given Python versions:

.. tabs::

   .. code-tab:: console CLI options

         nox --python 3.12
         nox -p 3.11 3.12

   .. code-tab:: console Environment variables

         NOXPYTHON=3.12 nox
         NOXPYTHON=3.11,3.12 nox

You can also use `pytest-style keywords`_ using ``-k`` or ``--keywords``, and
tags using ``-t`` or ``--tags`` to filter test sessions:

.. code-block:: console

    nox -k "not lint"
    nox -k "tests and not lint"
    nox -k "not my_tag"
    nox -t "my_tag" "my_other_tag"

.. _pytest-style keywords: https://docs.pytest.org/en/latest/usage.html#specifying-tests-selecting-tests


.. _running_paramed_sessions:

Specifying parametrized sessions
--------------------------------

If you have a :ref:`parametrized <parametrized>` session such as:

.. code-block:: python

    @nox.parametrize('django', ['1.9', '2.0'])
    def tests(session, django):
        ...

Then running ``nox --session tests`` will actually run all parametrized versions of the session. If you want the run the session with a particular set of parametrized arguments, you can specify them with the session name:

.. code-block:: console

    nox --session "tests(django='1.9')"
    nox --session "tests(django='2.0')"


.. _opt-default-venv-backend:

Changing the sessions default backend
-------------------------------------

By default Nox uses ``virtualenv`` as the virtual environment backend for the sessions, but it also supports ``uv``, ``conda``, ``mamba``, ``micromamba``, and ``venv`` as well as no backend (passthrough to whatever python environment Nox is running on). You can change the default behaviour by using ``-db <backend>`` or ``--default-venv-backend <backend>``. Supported names are ``('none', 'uv', 'virtualenv', 'conda', 'mamba', 'venv')``.


.. tabs::

   .. code-tab:: console CLI options

         nox -db conda
         nox --default-venv-backend conda

   .. code-tab:: console Environment variables

         NOX_DEFAULT_VENV_BACKEND=conda

.. note::

   The ``uv``, ``conda``, ``mamba``, and ``micromamba`` backends require their
   respective programs be pre-installed. ``uv`` is distributed as a Python
   package and can be installed with the ``nox[uv]`` extra.

You can also set this option with the ``NOX_DEFAULT_VENV_BACKEND`` environment variable, or in the Noxfile with ``nox.options.default_venv_backend``. In case more than one is provided, the command line argument overrides the environment variable, which in turn overrides the Noxfile configuration.

Note that using this option does not change the backend for sessions where ``venv_backend`` is explicitly set.

.. warning::

   The ``uv`` backend does not install anything by default, including ``pip``,
   as ``uv pip`` is used to install programs instead. If you need to manually
   interact with pip, you should install it with ``session.install("pip")``.

Backends that could be missing (``uv``, ``conda``, ``mamba``, and ``micromamba``) can have a fallback using ``|``, such as ``uv|virtualenv`` or ``micromamba|mamba|conda``. This will use the first item that is available on the users system.

If you need to check to see which backend was selected, you can access it via
``session.venv_backend`` in your noxfile.

.. _opt-force-venv-backend:

Forcing the sessions backend
----------------------------

You might work in a different environment than a project's default continuous integration settings, and might wish to get a quick way to execute the same tasks but on a different venv backend. For this purpose, you can temporarily force the backend used by **all** sessions in the current Nox execution by using ``-fb <backend>`` or ``--force-venv-backend <backend>``. No exceptions are made, the backend will be forced for all sessions run whatever the other options values and Noxfile configuration. Supported names are ``('none', 'uv', 'virtualenv', 'conda', 'mamba', 'micromamba', 'venv')``.

.. code-block:: console

    nox -fb conda
    nox --force-venv-backend conda


You can also set this option in the Noxfile with ``nox.options.force_venv_backend``. In case both are provided, the commandline argument takes precedence.

Finally note that the ``--no-venv`` flag is a shortcut for ``--force-venv-backend none`` and allows to temporarily run all selected sessions on the current python interpreter (the one running Nox).

.. code-block:: console

    nox --no-venv

.. _opt-reuse-existing-virtualenvs:
.. _opt-reuse-venv:

Re-using virtualenvs
--------------------

By default, Nox deletes and recreates virtualenvs every time it is run. This is
usually fine for most projects and continuous integration environments as
`pip's caching <https://pip.pypa.io/en/stable/cli/pip_install/#caching>`_ makes
re-install rather quick.  However, there are some situations where it is
advantageous to reuse the virtualenvs between runs.  Use ``-r`` or
``--reuse-existing-virtualenvs`` or for fine-grained control use
``--reuse-venv=yes|no|always|never``:

.. code-block:: console

    nox -r
    nox --reuse-existing-virtualenvs
    nox --reuse-venv=yes # preferred

If the Noxfile sets ``nox.options.reuse_existing_virtualenvs``, you can override the Noxfile setting from the command line by using ``--no-reuse-existing-virtualenvs``.
Similarly you can override ``nox.options.reuse_venvs`` from the Noxfile via the command line by using ``--reuse-venv=yes|no|always|never``.

.. note::

    ``--reuse-existing-virtualenvs`` is a alias for ``--reuse-venv=yes`` and ``--no-reuse-existing-virtualenvs`` is an alias for ``--reuse-venv=no``.

Additionally, you can skip the re-installation of packages when a virtualenv is reused.
Use ``-R`` or ``--reuse-existing-virtualenvs --no-install`` or ``--reuse-venv=yes --no-install``:

.. code-block:: console

    nox -R
    nox --reuse-existing-virtualenvs --no-install
    nox --reuse-venv=yes --no-install

The ``--no-install`` option causes the following session methods to return early:

- :func:`session.install <nox.sessions.Session.install>`
- :func:`session.conda_install <nox.sessions.Session.conda_install>`
- :func:`session.run_install <nox.sessions.Session.run_install>`

The ``never`` and ``always`` options in ``--reuse-venv`` gives you more fine-grained control
as it ignores when a ``@nox.session`` has ``reuse_venv=True|False`` defined.

These options have no effect if the virtualenv is not being reused.

.. _opt-running-extra-pythons:

Running additional Python versions
----------------------------------

In addition to Nox supporting executing single sessions, it also supports running Python versions that aren't specified using ``--extra-pythons``.

.. tabs::

   .. code-tab:: console CLI options

         nox --extra-pythons 3.8 3.9 3.10

   .. code-tab:: console Environment variables

         NOXEXTRAPYTHON=3.8,3.9,3.10 nox


This will, in addition to specified Python versions in the Noxfile, also create sessions for the specified versions.

This option can be combined with ``--python`` to replace, instead of appending, the Python interpreter for a given session:

.. tabs::

   .. code-tab:: console CLI options

         nox --python 3.11 --extra-python 3.11 -s lint

   .. code-tab:: console Environment variables

         NOXPYTHON=3.11 NOXEXTRAPYTHON=3.11 NOXSESSION=lint nox

Instead of passing both options, you can use the ``--force-python`` shorthand:

.. tabs::

   .. code-tab:: console CLI options

         nox --force-python 3.11 -s lint

   .. code-tab:: console Environment variables

         NOXFORCEPYTHON=3.11 NOXSESSION=lint nox

Also, you can specify ``python`` in place of a specific version. This will run the session
using the ``python`` specified for the current ``PATH``:

.. tabs::

   .. code-tab:: console CLI options

         nox --force-python python -s lint

   .. code-tab:: console Environment variables

         NOXFORCEPYTHON=python NOXSESSION=lint nox

.. _opt-stop-on-first-error:

Stopping if any session fails
-----------------------------

By default Nox will continue to run all sessions even if one fails. You can use ``--stop-on-first-error`` to make Nox abort as soon as the first session fails::

    nox --stop-on-first-error

If the Noxfile sets ``nox.options.stop_on_first_error``, you can override the Noxfile setting from the command line by using ``--no-stop-on-first-error``.


.. _opt-error-on-missing-interpreters:

Failing sessions when the interpreter is missing
------------------------------------------------

By default, when not on CI, Nox will skip sessions where the Python interpreter can't be found. If you want Nox to mark these sessions as failed, you can use ``--error-on-missing-interpreters``:

.. code-block:: console

    nox --error-on-missing-interpreters

If the Noxfile sets ``nox.options.error_on_missing_interpreters``, you can override the Noxfile setting from the command line by using ``--no-error-on-missing-interpreters``.

If being run on Continuous Integration (CI) systems, Nox will treat missing interpreters as errors by default to avoid sessions silently passing when the requested python interpreter is not installed. Nox does this by looking for an environment variable called ``CI`` which is a convention used by most CI providers.

.. _opt-error-on-external-run:

Disallowing external programs
-----------------------------

By default Nox will warn but ultimately allow you to run programs not installed in the session's virtualenv. You can use ``--error-on-external-run`` to make Nox fail the session if it uses any external program without explicitly passing ``external=True`` into :func:`session.run <nox.session.Session.run>`:

.. code-block:: console

    nox --error-on-external-run

If the Noxfile sets ``nox.options.error_on_external_run``, you can override the Noxfile setting from the command line by using ``--no-error-on-external-run``.

Specifying a different configuration file
-----------------------------------------

If for some reason your Noxfile is not named *noxfile.py*, you can use ``--noxfile`` or ``-f``:

.. code-block:: console

    nox --noxfile something.py
    nox -f something.py


.. _opt-envdir:

Storing virtualenvs in a different directory
--------------------------------------------

By default Nox stores virtualenvs in ``./.nox``, however, you can change this using ``--envdir``:

.. code-block:: console

    nox --envdir /tmp/envs


Skipping everything but install commands
----------------------------------------

There are a couple of cases where it makes sense to have Nox only run ``install`` commands, such as preparing an environment for offline testing or re-creating the same virtualenvs used for testing. You can use ``--install-only`` to skip ``run`` commands.

For example, given this Noxfile:

.. code-block:: python

    @nox.session
    def tests(session):
        session.install("pytest")
        session.install(".")
        session.run("pytest")


Running:

.. code-block:: console

    nox --install-only


Would run both ``install`` commands, but skip the ``run`` command:

.. code-block:: console

    nox > Running session tests
    nox > Creating virtualenv using python3.12 in ./.nox/tests
    nox > python -m pip install pytest
    nox > python -m pip install .
    nox > Skipping pytest run, as --install-only is set.
    nox > Session tests was successful.


.. _install-only-env:

Restricting private package index credentials to install commands
-----------------------------------------------------------------

When CI installs dependencies from a private package index, the credentials
(an authenticated ``PIP_INDEX_URL``/``PIP_EXTRA_INDEX_URL``, or a dedicated
token variable) are usually present in the outer environment. By default Nox
passes the environment to every subprocess it launches, including the test
commands and the commands that create or check the virtualenv, which means a
credential could be visible to processes that do not need it.

The ``install_only_env`` argument of :func:`@nox.session <nox.session>` names
the environment variables that should be treated as install-only
credentials:

.. code-block:: python

    import nox

    @nox.session(
        install_only_env=("PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL")
    )
    def tests(session: nox.Session) -> None:
        # Credential variables are stripped from this command.
        session.run("pytest")

        # Each install command that needs the credentials receives its own
        # one-time permit.
        permit = session.install_env()
        session.install("my-private-package", install_env=permit)

        permit = session.install_env()
        session.install("-r", "requirements-private.txt", install_env=permit)

The value must be a non-empty tuple of distinct, non-empty strings that
contain neither ``=`` nor a NUL character; invalid values are rejected with
``ValueError`` while the Noxfile is being decorated. Omitting the argument or
passing ``None`` keeps the default behavior.

This feature is only supported on Linux with the ``virtualenv`` backend (the
default). On another platform, or with another backend such as ``venv``,
``uv``, ``conda``/``mamba``/``micromamba`` or ``--no-venv``/``python=False``,
the session is rejected with ``ValueError`` before any session subprocess is
started.

For each execution of an enabled session, Nox snapshots the values of the
listed names that already exist in ``os.environ`` *before* the virtual
environment is created or checked. From that point on, none of the listed
keys are visible to:

- virtual environment creation and interpreter-check subprocesses;
- :meth:`session.run <nox.sessions.Session.run>`;
- :meth:`session.run_always <nox.sessions.Session.run_always>` and
  :meth:`session.run_install <nox.sessions.Session.run_install>` without a
  permit;
- :meth:`session.install <nox.sessions.Session.install>` without a permit.

This holds even when the same names are set in the outer environment, in
``session.env`` or in the ``env`` mapping passed to the command. All other
variables are merged exactly as before, and neither the mappings passed by the
Noxfile nor ``os.environ`` are modified.

An enabled session obtains a fresh, one-time permit with
``permit = session.install_env()`` while it is executing; calling it on a
session without ``install_only_env`` or after the session has finished raises
``ValueError``. The captured values are delivered to exactly one install
command by passing the permit as ``install_env=permit`` to
:meth:`session.install <nox.sessions.Session.install>` or
:meth:`session.run_install <nox.sessions.Session.run_install>` (the
``run_always`` alias accepts it as well). Names that were absent from the
outer environment at capture time are still not passed, even when
``include_outer_env=False`` is combined with an ``env`` mapping that provides
the same name. ``install_env=None`` (the default) means no permit, so the
listed variables stay stripped.

Permits enforce strict one-shot, concurrency-safe delivery:

- A single permit starts at most one subprocess. Reusing it while that
  subprocess is running, or after it has started (including when it exits
  non-zero), raises ``ValueError`` immediately.
- Forged permits, permits issued by another session execution, and permits
  from an already ended session are rejected with ``ValueError``.
- If the program cannot be found or an error occurs before the child process
  is created, the permit is not consumed and can be used again.
- Commands launched with a different permit or with no permit are unaffected
  while one permit is in use.

The usual ``--no-install`` skip conditions still apply to
``session.install`` and ``session.run_install``; a skipped call does not
consume the permit.

A typical CI Noxfile therefore reads the credential from the CI environment
(e.g. a secret exposed as ``PIP_INDEX_URL`` or a custom token variable),
keeps it away from all other commands, and hands it to each private-index
install through a permit:

.. code-block:: python

    import nox

    @nox.session(install_only_env=("PIP_INDEX_URL",))
    def release_tests(session: nox.Session) -> None:
        permit = session.install_env()
        session.install("private-wheel", install_env=permit)

        # This command never sees PIP_INDEX_URL.
        session.run("pytest")

For a custom install command that reads a token variable directly, list that
variable name and deliver it with ``session.run_install``:

.. code-block:: python

    @nox.session(install_only_env=("PRIVATE_INDEX_TOKEN",))
    def build(session: nox.Session) -> None:
        permit = session.install_env()
        session.run_install(
            "python",
            "-m",
            "pip",
            "install",
            "my-private-package",
            install_env=permit,
        )


.. _command-budget:

Sharing one time budget across a session's commands
---------------------------------------------------

A shared CI job often runs several time-consuming commands inside a single
session (installing dependencies, running tests, building artifacts). Without
a limit, one slow command can consume the whole job's time allowance. The
``command_budget`` argument of :func:`@nox.session <nox.session>` gives *one*
millisecond budget that is shared by every command started during one
execution of the session:

.. code-block:: python

    import nox

    @nox.session(command_budget=120_000)  # 120 seconds, in milliseconds
    def tests(session: nox.Session) -> None:
        session.install("-r", "requirements.txt")
        session.run("pytest", "-q")
        session.run("python", "-m", "build")

The value must be a positive integer number of milliseconds. Booleans
(including ``True``/``False``, which are integers in Python) and any other
invalid value (floats, strings, zero, negative numbers, ...) raise
``ValueError`` while the Noxfile is being decorated. Omitting the argument or
passing ``None`` keeps the historical behavior with no budget.

The budget is shared by the commands started through
:meth:`session.run <nox.sessions.Session.run>`,
:meth:`session.run_always <nox.sessions.Session.run_always>`,
:meth:`session.run_install <nox.sessions.Session.run_install>` and
:meth:`session.install <nox.sessions.Session.install>` (``run_always`` is an
alias for ``run_install``). Each command is timed with a monotonic clock from
the successful creation of its direct child process until Nox obtains its
exit status, and its exact elapsed time (nanosecond precision; the total is
never rounded to whole milliseconds) is added to the shared total. When several
commands run concurrently (for example from threads started by the session
function), their overlapping durations are counted separately and parallel
execution is still allowed.

The following are **not** charged to the budget:

- creation or checking of the virtual environment (which launches its own
  subprocesses before the session callback runs);
- the session callback itself and Python callables passed to ``session.run``;
- installs and commands skipped by ``--install-only``, ``--no-install`` or
  the reused-environment rules;
- launch failures (for example a missing executable or a failure before the
  child process is created).

Each execution of a session gets a fresh budget: running the same session
again (or executing its ``SessionRunner`` a second time) starts the total at
zero.

This feature is only supported on Linux with the ``virtualenv`` backend (the
default). On another platform, or with another backend such as ``venv``,
``uv``, ``conda``/``mamba``/``micromamba`` or ``--no-venv``/``python=False``,
the session is judged failed before the virtual environment is created.

Enforcement and failure semantics
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

When the accumulated command time reaches the budget, Nox stops the direct
child processes of the budgeted calls that are still running and waits for
them to exit before the corresponding calls return. Children whose launch was
started just before exhaustion but only started successfully afterwards are
stopped and waited for as well. Once the budget is exhausted, no new actual
subprocess is started; affected calls raise
``nox.command.CommandBudgetExceeded``, which is a subclass of
``nox.command.CommandFailed`` and can therefore be caught as ``CommandFailed``
as well.

A command that had already obtained its exit status before the budget was
reached keeps its normal return value and output handling; in particular, the
command whose accounting crosses the limit is allowed to finish normally.
Because the budget is a *total* of elapsed command time, a single sequential
command that runs longer than the remaining budget is charged its full
duration when it exits; the session is then marked failed because the budget
was exhausted, and any later command is refused.

Calls to the four budgeted methods made after the session callback has
returned raise ``RuntimeError``. When the callback finishes while calls
are still in flight (typically commands running in user-spawned threads), Nox
waits for all of them to complete before deciding the session result.

Exhaustion always makes the session result failed, even if the callback catches
``CommandBudgetExceeded`` (or any other budget error) and returns normally.
Sessions that :ref:`require <requires-sessions>` an exhausted session are
therefore aborted and do not run. With ``nox --report PATH``, each
budget-enabled session object in the report gains a boolean
``command_budget_exhausted`` field recording whether that execution reached
its limit:

.. code-block:: json

    {
      "name": "tests",
      "result": "failed",
      "result_code": 0,
      "signatures": ["tests"],
      "command_budget_exhausted": true
    }

A typical CI Noxfile can use the budget as a coarse shared guard for the
whole session while still letting the callback react to the enforcement
error, for example to print a clearer message:

.. code-block:: python

    import nox

    @nox.session(command_budget=300_000)
    def ci(session: nox.Session) -> None:
        try:
            session.install("pytest")
            session.run("pytest", "tests", "-q")
        except nox.command.CommandBudgetExceeded:
            session.error("The session exceeded its shared 300 s command budget")


Forcing non-interactive behavior
--------------------------------

:attr:`session.interactive <nox.sessions.Session.interactive>` can be used to tell if Nox is being run from an interactive terminal (such as an actual human running it on their computer) vs run in a non-interactive terminal (such as a continuous integration system).

.. code-block:: python

    @nox.session
    def docs(session):
        ...

        if session.interactive:
            nox.run("sphinx-autobuild", ...)
        else:
            nox.run("sphinx-build", ...)

Sometimes it's useful to force Nox to see the session as non-interactive. You can use the ``--non-interactive`` argument to do this:

.. code-block:: bash

    nox --non-interactive


This will cause ``session.interactive`` to always return ``False``.


Controlling color output
------------------------

By default, Nox will output colorful logs if you're using in an interactive
terminal. However, if you are redirecting ``stderr`` to a file or otherwise
not using an interactive terminal, or the environment variable ``NO_COLOR`` is
set, Nox will output in plaintext. If this is not set, and ``FORCE_COLOR`` is
present, color will be forced.

You can manually control Nox's output using the ``--nocolor`` and ``--forcecolor`` flags.

For example, this will always output colorful logs:

.. code-block:: console

    nox --forcecolor

However, this will never output colorful logs:

.. code-block:: console

    nox --nocolor


.. _opt-report:


Controlling commands verbosity
------------------------------

By default, Nox will only show output of commands that fail, or, when the commands get passed ``silent=False``.
By passing ``--verbose`` to Nox, all output of all commands run is shown, regardless of the silent argument.


Outputting a machine-readable report
------------------------------------

You can output a report in ``json`` format by specifying ``--report``:

.. code-block:: console

    nox --report status.json


Converting from tox
-------------------

Nox has experimental support for converting ``tox.ini`` files into ``noxfile.py`` files. This doesn't support every feature of tox and is intended to just do most of the mechanical work of converting over- you'll likely still need to make a few changes to the converted ``noxfile.py``.

To use the converter, install ``nox`` with the ``tox_to_nox`` extra:

.. code-block:: console

    pip install --upgrade nox[tox_to_nox]

Then, just run ``tox-to-nox`` in the directory where your ``tox.ini`` resides:

.. code-block:: console

    tox-to-nox

This will create a ``noxfile.py`` based on the environments in your ``tox.ini``. Some things to note:

- `Generative environments`_ work, but will be converted as individual environments. ``tox-to-nox`` isn't quite smart enough to turn these into :ref:`parametrized <running_paramed_sessions>` sessions, but it should be straightforward to manually pull out common configuration for parametrization.
- Due to the way tox parses its configuration, all `substitutions`_ are baked in when converting. This means you'll need to replace the static strings in the ``noxfile.py`` with appropriate variables.
- Several non-common tox options aren't implemented, but it's possible to do so. Please file a feature request if you run into one you think will be useful.

.. _Generative environments: http://tox.readthedocs.io/en/latest/config.html#generating-environments-conditional-settings
.. _substitutions: http://tox.readthedocs.io/en/latest/config.html#substitutions


Shell Completion
----------------
Add the appropriate command to your shell's config file
so that it is run on startup. You will likely have to restart
or re-login for the autocompletion to start working.

bash

.. code-block:: console

    eval "$(register-python-argcomplete nox)"

zsh

.. code-block:: console

    # To activate completions for zsh you need to have
    # bashcompinit enabled in zsh:
    autoload -U bashcompinit
    bashcompinit

    # Afterwards you can enable completion for Nox:
    eval "$(register-python-argcomplete nox)"

tcsh

.. code-block:: console

    eval `register-python-argcomplete --shell tcsh nox`

fish

.. code-block:: console

    register-python-argcomplete --shell fish nox | .
