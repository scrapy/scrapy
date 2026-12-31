.. _topics-contributing:

======================
Contributing to Scrapy
======================

.. important::

    Double-check that you are reading the most recent version of this document
    at https://docs.scrapy.org/en/master/contributing.html

    By participating in this project you agree to abide by the terms of our
    `Code of Conduct
    <https://github.com/scrapy/scrapy/blob/master/CODE_OF_CONDUCT.md>`_. Please
    report unacceptable behavior to opensource@zyte.com.

Before you start
================

Reviewing issues and pull requests takes time from the few people who maintain
Scrapy, so please follow these rules:

*   Only open an issue or a pull request about something that affects a project
    where you use Scrapy, unless a maintainer asked you to work on it. This
    includes pull requests for existing issues.

*   Describe that project, and your workaround if you have one. You do not need
    to name the websites involved.

*   You are welcome to use AI tools to investigate and fix what affects you.
    Do not use them to find things to report or fix.

*   `Report security issues in private`_. They do not need to affect you.

We close issues and pull requests that do not follow these rules.

You can also help by answering questions and sharing what you build in the
`Scrapy community`_.

.. _reporting-bugs:

Reporting bugs
==============

Before you report a bug:

*   Check the :ref:`FAQ <faq>`, and ask in the `Scrapy community`_ if you are
    not sure that what you see is a bug.

*   Search the `open issues`_. If the bug is already reported, read the whole
    thread, and comment if you have something useful to add.

Write a complete and specific report. We do not have your project, so include
everything that is needed to reproduce the bug, in the smallest possible
example. See `How to create a Minimal, Reproducible Example`_.

.. _How to create a Minimal, Reproducible Example: https://stackoverflow.com/help/minimal-reproducible-example

.. _find-work:

Finding work
============

The best thing to work on is whatever gets in your way when you use Scrapy: a
bug that you hit, a feature that you miss, or documentation that did not answer
your question. If you have not used Scrapy yet, start by building something
with it.

If there is an open issue about it, read the entire issue thread before you ask
questions. That includes related issues and pull requests that show up in the
issue thread when the issue is mentioned elsewhere.

We do not assign issues, and you do not need to announce that you are going to
start working on an issue either. If an issue affects you and nobody is working
on it, :ref:`write a patch for it <writing-patches>`.

If there is an active pull request for it, help with that one instead of
opening another, e.g. by trying it on your project and commenting on how it
went.

If there is no open issue about it, open a pull request if you can, since it is
easier to discuss a concrete proposal. Otherwise, open an issue. Do not open
both.

.. _dev-setup:

Setting up a development environment
====================================

Before you can write a patch, you need a local copy of the Scrapy code base
that you can run and modify:

#.  Follow GitHub’s `contributing to a project`_ guide to fork the Scrapy
    repository, clone your fork and create a branch for your changes.

#.  Install your clone, ideally inside :ref:`a virtual environment
    <intro-using-virtualenv>`, so that ``scrapy`` runs your code:

    .. code-block:: bash

        pip install -e .

#.  Set up :ref:`pre-commit <scrapy-pre-commit>`, and install :doc:`tox
    <tox:index>`, which is what :ref:`runs the tests <running-tests>`:

    .. code-block:: bash

        pip install tox

.. _writing-patches:

Writing patches
===============

Patches should:

*   Contain the minimum amount of code required for a single change. Send
    unrelated changes, including style changes, as separate patches.

*   Include :ref:`tests <write-tests>` for the bug fixed or the functionality
    added, and pass all existing tests.

*   Include :ref:`documentation changes <documentation-policies>` if they add
    or change a public API.

*   Only remove deprecated code if at least 1 year (12 months) has passed since
    the release that introduced the deprecation. See :ref:`deprecation-policy`.

.. _submitting-patches:

Submitting patches
==================

Submit your patch as a `pull request`_ on GitHub:

*   Use a short title that describes the change, e.g. "Fix hanging when an
    exception occurs in start_requests" instead of "Fix for #411".

*   Explain in one or two sentences what changes and why.

*   If it resolves an open issue, `link it`_, e.g. ``Resolves #123``.

If a pull request for the same problem has stalled, you can open a new one,
either from scratch or on top of the original commits, so that their author
gets credit. Either way, address any pending feedback.

.. _link it: https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/linking-a-pull-request-to-an-issue#linking-a-pull-request-to-an-issue-using-a-keyword

.. _coding-style:
.. _scrapy-pre-commit:

Coding style
============

We use `pre-commit`_ to format code with Ruff_ and to catch simple issues.
`Install it <https://pre-commit.com/#installation>`__, and run the following
command at the root of your clone, so that it checks every commit you create:

.. code-block:: bash

    pre-commit install

If it finds issues, it aborts the commit. It fixes some issues on its own, in
which case you only need to commit again. Fix the rest by hand.

.. _pre-commit: https://pre-commit.com/
.. _Ruff: https://docs.astral.sh/ruff/

.. _documentation-policies:

Documentation policies
======================

For reference documentation of API members (classes, methods, etc.) use
docstrings and make sure that the Sphinx documentation uses the
:mod:`~sphinx.ext.autodoc` extension to pull the docstrings. API reference
documentation should follow docstring conventions (`PEP 257`_) and be
IDE-friendly: short, to the point, and it may provide short examples.

Other types of documentation, such as tutorials or topics, should be covered in
files within the ``docs/`` directory. This includes documentation that is
specific to an API member, but goes beyond API reference documentation.

Documentation updates that cover new or modified features must use Sphinx’s
:rst:dir:`versionadded` and :rst:dir:`versionchanged` directives. Use
``VERSION`` as version, we will replace it with the actual version right before
the corresponding release. When we release a new major or minor version of
Scrapy, we remove these directives if they are older than 3 years.

Documentation about deprecated features must be removed as those features are
deprecated, so that new readers do not run into it. New deprecations and
deprecation removals are documented in the :ref:`release notes <news>`.

.. _write-tests:

Tests
=====

Tests are implemented using pytest_. Running tests requires :doc:`tox
<tox:index>`.

.. _pytest: https://pytest.org

.. _running-tests:

Running tests
-------------

To run specific tests on your default Python version, pass their path after
``--``, along with any other :doc:`pytest <pytest:index>` option::

    tox -e py -- tests/test_loader.py -x

Replace ``py`` with any other environment from :file:`tox.ini`, e.g. ``py314``
for Python 3.14. To run all tests on every environment, run ``tox``.

Some tests need a ``mitmdump`` executable (from mitmproxy_) to test against a
fully featured proxy server; they are skipped when one cannot be found
(``mitmproxy`` is intentionally not a test dependency that would be installed
into test venvs, as that sometimes leads to various dependency conflicts).
To run these tests, make ``mitmdump`` available in one of these ways:

* install ``mitmproxy`` so that ``mitmdump`` is on your ``PATH``, e.g. with
  pipx_ (``pipx install mitmproxy``) or uv_ (``uv tool install mitmproxy``);

* have uv_ installed, in which case the tests will run
  ``uvx --from mitmproxy mitmdump``;

* set the ``MITMDUMP`` environment variable to the path of a ``mitmdump``
  executable.

Writing tests
-------------

Write tests for real scenarios, with as little mocking as possible. We usually
prefer end-to-end tests.

Tests are in the `tests/`_ directory, in modules usually named after the module
that they test, e.g. the tests of ``scrapy.loader`` are in
:file:`tests/test_loader.py`.

.. _contributing to a project: https://docs.github.com/en/get-started/exploring-projects-on-github/contributing-to-a-project
.. _mitmproxy: https://mitmproxy.org/
.. _open issues: https://github.com/scrapy/scrapy/issues
.. _PEP 257: https://peps.python.org/pep-0257/
.. _pipx: https://pipx.pypa.io/
.. _pull request: https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/proposing-changes-to-your-work-with-pull-requests/creating-a-pull-request
.. _Report security issues in private: https://github.com/scrapy/scrapy/security/advisories/new
.. _Scrapy community: https://scrapy.org/community/
.. _tests/: https://github.com/scrapy/scrapy/tree/master/tests
.. _uv: https://docs.astral.sh/uv/
