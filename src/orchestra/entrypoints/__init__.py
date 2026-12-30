"""One entry point per container role (#165).

Every role used to run the same image and the same ``orchestra`` command, so the console
could import the agent runtime and the trigger could plan a task. Each module here is the
whole of what its role needs: the image is built from the same list, so a module that is
not here is not in the container, and a container that cannot import a thing is a stronger
statement than one that is told not to.

The operator's `orchestra` command still exists, with every subcommand, in the agent image.
"""
