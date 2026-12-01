"""The kit's HTTP surface: liveness for the deploy health gate.

This repo is a command-line kit, not a web application. The subdomain exists so the AWS
track has something to smoke-test after a deploy, and this package is the smallest server
that makes that honest. The exam-coverage map at `GET /` is slice 19.11's, not this one's.
"""
