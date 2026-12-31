"""Run tests inside a disposable copy and write JSON. Started by mutate.py, never by hand."""
import json
import os
import sys
import time
import unittest


class Recorder(unittest.TestResult):
    def __init__(self, coverage=None):
        super().__init__()
        self.coverage = coverage
        self.bad = {}
        self.seconds = {}

    def startTest(self, test):
        super().startTest(test)
        self.started = time.monotonic()
        if self.coverage:
            self.coverage.switch_context(test.id())

    def stopTest(self, test):
        self.seconds[test.id()] = round(time.monotonic() - self.started, 3)
        if self.coverage:
            self.coverage.switch_context('')
        super().stopTest(test)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.bad[test.id()] = 'assertion'

    def addError(self, test, err):
        super().addError(test, err)
        # An assertion outranks a crash when a test reports both.
        self.bad.setdefault(getattr(test, 'id', lambda: str(test))(), 'error:' + err[0].__name__)

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err:
            self.bad[test.id()] = 'assertion' if issubclass(err[0], test.failureException) else 'error:' + err[0].__name__


def traced(output):
    import coverage
    tracer = coverage.Coverage(data_file=output + '.cov', source=['.'], omit=['tests/*', 'docs/*'], branch=False)
    recorder = Recorder(tracer)
    tracer.start()
    unittest.defaultTestLoader.discover('tests', top_level_dir='.').run(recorder)
    tracer.stop()
    tracer.save()
    return recorder


def main():
    output, names = sys.argv[1], sys.argv[2]
    sys.path.insert(0, os.getcwd())
    if names == '-':
        recorder = traced(output)
    else:
        recorder = Recorder()
        with open(names, encoding='utf-8') as file:
            unittest.defaultTestLoader.loadTestsFromNames(json.load(file)).run(recorder)
    with open(output, 'w', encoding='utf-8') as file:
        json.dump(dict(count=recorder.testsRun, bad=recorder.bad, seconds=recorder.seconds), file)
    # A mutant may leave threads behind. The answer is already on disk.
    os._exit(0)


if __name__ == '__main__':
    main()
