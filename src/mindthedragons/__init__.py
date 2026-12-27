"""The Mind the Dragons Hatchling for Python.

    from mindthedragons import track

    track(server, key=os.environ.get("MINDTHEDRAGONS_KEY"), endpoint="...")

track() is the one-line install. identify() says who a call is for from inside a tool.
create_recorder() is the plain function for servers the one line does not cover. flush() waits
until everything is sent, for platforms that stop all work once an answer is out.
"""

from ._recorder import SDK_VERSION as __version__
from ._recorder import Recorder
from ._track import Seen, create_recorder, flush, identify, track

__all__ = ["track", "identify", "create_recorder", "flush", "Recorder", "Seen", "__version__"]
