"""Iron Rod : le texte de `cron run --prompt` suit le worker externe (v0.23.0 le perd)."""
from unittest.mock import Mock


def _handoff(monkeypatch, **kwargs):
    from cron import scheduler

    launch = Mock(return_value=True)
    monkeypatch.setattr(scheduler, "create_execution", Mock(return_value={"id": "exec-x"}))
    monkeypatch.setattr(scheduler, "_launch_external_cron_worker", launch)
    monkeypatch.setattr(scheduler, "run_job", Mock(side_effect=AssertionError("ran in gateway")))
    job = {"id": "x-job"}
    assert scheduler.run_one_job(job, adapters=None, **kwargs) is True
    return job, launch


def test_extra_prompt_is_handed_to_external_worker(monkeypatch):
    job, launch = _handoff(monkeypatch, extra_prompt="vérifier la boîte Gmail")
    launch.assert_called_once_with(job, extra_prompt="vérifier la boîte Gmail")


def test_without_extra_prompt_upstream_signature_is_kept(monkeypatch):
    job, launch = _handoff(monkeypatch)
    launch.assert_called_once_with(job)
