"""Importing question banks (issues 46 and 48). The plan is in docs/IMPORT_PLAN.md.

    readers    a file -> numbered pages of text and pictures
    extract    the requests made to the model, and the shape of its replies
    assemble   replies -> questions with their answers, and the automatic checks
    publish    an approved question -> the archive
    worker     runs the requests in the background, step by step
"""
