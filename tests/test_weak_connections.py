"""
Tests for weak connections between models in the same group: two hybrid models
exchange messages several times within one time step (a same-step loop).
The loop ends when the non-persistent output is no longer sent.
"""
import csv

import pytest
from schema import SchemaError

from illuminator.builder import ModelConstructor
from illuminator.builder.model import SimulatorType, IlluminatorModel
from illuminator.engine import Simulation, check_groups_consecutive
from illuminator.schema.simulation import schema
import illuminator.models

ROUNDS = 3  # price updates per time step before the pricer stops sending


class Pricer(ModelConstructor):
    """Raises the price for every new plan; stops sending after ROUNDS rounds."""
    parameters = {}
    inputs = {'plan': 0}
    outputs = {}
    states = {'price': None}
    simulator_type = SimulatorType.HYBRID  # HYBRID: steps on its own schedule and when triggered by inputs.
    triggers = ['plan']
    non_persistent = ['price']  # a non-persistent attribute that is unset (None) is not sent at all
    log = []  # (time, round) of every step, shared across instances

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.rounds = 0
        self.last_time = None

    def step(self, time, inputs, max_advance=900):
        self.rounds = self.rounds + 1 if time == self.last_time else 1
        self.last_time = time
        Pricer.log.append((time, self.rounds))
        self.set_states({'price': self.rounds if self.rounds <= ROUNDS else None})
        return time + self._model.time_step_size


class OneStepPricer(ModelConstructor):
    """Sets the price once per time step and never resets it to None itself.
    The framework must clear the non-persistent price after it is sent,
    otherwise the old price is re-sent every round and the loop never ends."""
    parameters = {}
    inputs = {'plan': 0}
    outputs = {}
    states = {'price': None}
    simulator_type = SimulatorType.HYBRID
    triggers = ['plan']
    non_persistent = ['price']
    log = []  # (time, round) of every step, shared across instances

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.rounds = 0
        self.last_time = None

    def step(self, time, inputs, max_advance=900):
        self.rounds = self.rounds + 1 if time == self.last_time else 1
        if time != self.last_time:
            self.set_states({'price': 1})   # set only in the first round
        self.last_time = time               # later rounds: price not touched
        OneStepPricer.log.append((time, self.rounds))
        return time + self._model.time_step_size


class Planner(ModelConstructor):
    """Re-plans every time it receives a new price."""
    parameters = {}
    inputs = {'price': 0}
    outputs = {}
    states = {'plan': 0}
    simulator_type = SimulatorType.HYBRID
    triggers = ['price']

    def step(self, time, inputs, max_advance=900):
        price = self.unpack_inputs(inputs).get('price') or 0
        self.set_states({'plan': price})
        return time + self._model.time_step_size


@pytest.fixture(autouse=True)
def register_test_models(monkeypatch):
    """Make the test models available to Illuminator for one test only"""
    test_models = [Pricer, OneStepPricer, Planner]
    for model in test_models:
        monkeypatch.setattr(illuminator.models, model.__name__, model, raising=False)
    monkeypatch.setattr(illuminator.models, '__all__',
                        illuminator.models.__all__ + [m.__name__ for m in test_models])


def make_config(tmp_path, group=True, pricer_type='Pricer'):
    models = [
        {'name': 'Pricer1', 'type': pricer_type, 'inputs': {'plan': 0}, 'states': {'price': None}},
        {'name': 'Planner1', 'type': 'Planner', 'inputs': {'price': 0}, 'states': {'plan': 0}},
    ]
    if group:
        for m in models:
            m['group'] = 'loop'
    return {
        'scenario': {'name': 'weak loop', 'start_time': '2012-01-01 00:00:00',
                     'end_time': '2012-01-01 00:45:00', 'time_resolution': 900},
        'models': models,
        'connections': [
            {'from': 'Planner1.plan', 'to': 'Pricer1.plan', 'time_shifted': False},
            {'from': 'Pricer1.price', 'to': 'Planner1.price', 'time_shifted': False, 'weak': True},
        ],
        'monitor': {'file': str(tmp_path / 'out.csv'), 'items': ['Planner1.plan']},
    }


def test_schema_accepts_group_and_weak(tmp_path):
    config = make_config(tmp_path)
    for c in config['connections']:
        c.pop('time_shifted')
    schema.validate(config)


def test_schema_rejects_empty_group(tmp_path):
    config = make_config(tmp_path)
    config['models'][0]['group'] = ''
    with pytest.raises(SchemaError):
        schema.validate(config)


def test_weak_loop_iterates_within_step_and_stops(tmp_path):
    Pricer.log.clear()
    Simulation(make_config(tmp_path)).run()

    steps = sorted({t for t, _ in Pricer.log})
    assert steps == [0, 1, 2]  # end_time is exclusive: 00:00, 00:15, 00:30
    for t in steps:
        # ROUNDS rounds that send a price, plus one final round that sends nothing
        assert max(r for s, r in Pricer.log if s == t) == ROUNDS + 1
    with open(tmp_path / 'out.csv', newline='') as f:
        plans = [float(row['Planner1.plan']) for row in csv.DictReader(f)]
    assert plans == [ROUNDS] * 3  # the last price sent in each step reached the planner


def test_non_persistent_value_set_once_is_sent_once(tmp_path):
    """A non-persistent value set only in the first round must not be re-sent in later rounds."""
    OneStepPricer.log.clear()
    Simulation(make_config(tmp_path, pricer_type='OneStepPricer')).run()

    steps = sorted({t for t, _ in OneStepPricer.log})
    assert steps == [0, 1, 2]
    for t in steps:
        # round 1 sends the price, round 2 (triggered by the new plan) sends nothing
        assert max(r for s, r in OneStepPricer.log if s == t) == 2

    with open(tmp_path / 'out.csv', newline='') as f:
        plans = [float(row['Planner1.plan']) for row in csv.DictReader(f)]
    assert plans == [1, 1, 1]  # the planner received the price at every time step


def test_weak_loop_without_group_fails(tmp_path):
    with pytest.raises(Exception, match='Weak connections may only be used in groups'):
        Simulation(make_config(tmp_path, group=False)).run()


def test_weak_into_trigger_needs_no_yaml_inputs(tmp_path):
    """A model that is triggered by a weak connection does not need to declare the input in the yaml."""
    config = make_config(tmp_path)
    planner = config['models'].pop(1)
    del planner['inputs']  # leave inputs out entirely -> class default is used
    config['models'].insert(0, planner)  # list Planner1 first (avoids set_current_model inheritance)
    Simulation(config).run()  # passes if no error is raised


def test_weak_into_trigger_needs_no_yaml_states_on_sender(tmp_path):
    """The sender of a weak connection into a trigger input needs no YAML states."""
    config = make_config(tmp_path)
    del config['models'][0]['states']     # Pricer1 → falls back to its class states {'price': None}
    Simulation(config).run()


def test_non_persistent_not_allowed_on_time_based():
    """A time-based simulator must not have non-persistent attributes."""
    with pytest.raises(ValueError, match="Non-persistent attributes are not allowed in"):
        IlluminatorModel(states={'reading': 0}, non_persistent=['reading'],
                         simulator_type=SimulatorType.TIME_BASED)


def test_non_persistent_must_be_output_or_state():
    """A non-persistent attribute must be either an output or a state."""
    with pytest.raises(ValueError, match="Non-persistent attribute: price must be either an output or a state"):
        IlluminatorModel(states={'cost': 0}, non_persistent=['price'],
                         simulator_type=SimulatorType.HYBRID)


def test_group_members_must_be_consecutive():
    """Models that share a group must be listed consecutively in the models list."""
    models = [{'name': 'A', 'group': 'g'}, {'name': 'N'}, {'name': 'B', 'group': 'g'}]
    with pytest.raises(ValueError, match="group 'g' must be listed consecutively"):
        check_groups_consecutive(models)


def test_consecutive_groups_are_accepted():
    """Consecutive groups are accepted."""
    models = [{'name': 'A', 'group': 'g'}, {'name': 'B', 'group': 'g'}, {'name': 'N'},
              {'name': 'C', 'group': 'h'}, {'name': 'D', 'group': 'h'}]
    check_groups_consecutive(models)     # must not raise


def test_triggers_not_allowed_on_time_based():
    """A time-based model cannot have triggers."""
    with pytest.raises(ValueError, match="Model 'Model': triggers are not allowed in time-based simulators"):
        IlluminatorModel(inputs={'x': 0}, triggers=['x'],
                         simulator_type=SimulatorType.TIME_BASED)


def test_triggers_required_on_event_based():
    """An event-based model must have at least one trigger."""
    with pytest.raises(ValueError, match="Model 'Model': triggers are required in event-based simulators"):
        IlluminatorModel(inputs={'x': 0}, triggers=[],
                         simulator_type=SimulatorType.EVENT_BASED)
