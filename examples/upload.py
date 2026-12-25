"""A stand-in for a job that needs the network: send a few bytes, or exit with 1.

    python examples/upload.py HOST:PORT
"""
import http.client
import sys

connection = http.client.HTTPConnection(sys.argv[1], timeout=5)
try:
    connection.request("POST", "/", body=b"hello")
    status = connection.getresponse().status
except OSError as exc:
    sys.exit("upload failed: {}".format(exc))
if status != 204:
    sys.exit("upload failed: HTTP status {}".format(status))
print("uploaded")
