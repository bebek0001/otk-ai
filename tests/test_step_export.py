from integrations.kompas.step_export import _save_as_step_api7


class _FakeAdditionFormatParam:
    def __init__(self):
        self.format = None
        self.initialized = False

    def Init(self):
        self.initialized = True
        return True


class _FakeKompasDocument3D:
    def __init__(self, save_result=True, step_file=True):
        self.params = _FakeAdditionFormatParam()
        self.save_result = save_result
        self.step_file = step_file

    def AdditionFormatParam(self):
        return self.params

    def SaveAsToAdditionFormat(self, path, params):
        assert params is self.params
        assert params.initialized
        assert params.format == 3
        if self.step_file:
            with open(path, "wb") as stream:
                stream.write(b"ISO-10303-21;\nHEADER;\n")
        return self.save_result


def test_api7_export_uses_documented_step_format(tmp_path):
    doc = _FakeKompasDocument3D()
    attempts = []
    output = tmp_path / "part.step"

    assert _save_as_step_api7(doc, str(output), attempts) is True
    assert output.read_bytes().startswith(b"ISO-10303-21")
    assert attempts == ["IKompasDocument3D.SaveAsToAdditionFormat(STEP) -> успех"]


def test_api7_export_rejects_false_result(tmp_path):
    doc = _FakeKompasDocument3D(save_result=False)
    attempts = []

    assert _save_as_step_api7(doc, str(tmp_path / "part.step"), attempts) is False
    assert "КОМПАС вернул отказ" in attempts[-1]


def test_api7_export_rejects_non_step_file(tmp_path):
    doc = _FakeKompasDocument3D(step_file=False)
    attempts = []

    assert _save_as_step_api7(doc, str(tmp_path / "part.step"), attempts) is False
    assert "не распознан как STEP" in attempts[-1]
