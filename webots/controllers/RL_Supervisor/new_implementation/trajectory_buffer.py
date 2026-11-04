"""Store per-stream rollout transitions and prepare PPO training data."""

# MIT License
#
# Copyright (c) 2026 Andreas Merkle (web@blue-andi.de)
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

################################################################################
# Imports
################################################################################

from dataclasses import dataclass
from typing import NamedTuple, Optional

import numpy as np
import tensorflow as tf

################################################################################
# Variables
################################################################################

################################################################################
# Classes
################################################################################


@dataclass(frozen=True)
class EpisodeStatistics:
    """Summarize completed episodes in one stored rollout."""

    mean_episode_reward: float
    mean_episode_steps: float
    completed_episode_count: int


@dataclass(frozen=True)
class Transition:  # pylint: disable=too-many-instance-attributes
    """Represent one immutable environment transition for PPO training."""

    observation: np.ndarray
    action: float
    adjusted_log_probability: float
    value: float
    reward: float
    done: bool
    episode: int
    step: int


class TrainingBatch(NamedTuple):
    """Group the named tensors used for PPO training."""

    observations: tf.Tensor
    actions: tf.Tensor
    old_log_probabilities: tf.Tensor
    returns: tf.Tensor
    normalized_advantages: tf.Tensor


class Memory:
    """Store ordered transitions for independent streams and derive PPO data."""

    def __init__(
        self,
        training_transition_threshold: int,
        gamma: float,
        gae_lambda: float,
    ) -> None:
        """Initialize an empty trajectory memory.

        Parameters
        ----------
        training_transition_threshold:
            Minimum total number of stored transitions required for training.
        gamma:
            Discount factor used for returns and generalized advantage
            estimation.
        gae_lambda:
            Generalized advantage estimation decay factor.

        Returns
        -------
        None
        """

        if training_transition_threshold <= 0:
            raise ValueError(
                "training_transition_threshold must be a positive integer."
            )
        if not 0.0 <= gamma <= 1.0:
            raise ValueError("gamma must be between 0.0 and 1.0.")
        if not 0.0 <= gae_lambda <= 1.0:
            raise ValueError("gae_lambda must be between 0.0 and 1.0.")

        self._transitions_by_stream: dict[int, list[Transition]] = {}
        self._transition_count = 0
        self._observation_shape: Optional[tuple[int, ...]] = None
        self._training_transition_threshold = training_transition_threshold
        self._gamma = float(gamma)
        self._gae_lambda = float(gae_lambda)

    def store_transition(
        self,
        stream_index: int,
        transition: Transition,
    ) -> None:
        """Store one transition after validating shape and stream order.

        Parameters
        ----------
        stream_index:
            Identifier of the independent interaction stream.
        transition:
            Completed environment interaction to append.

        Returns
        -------
        None
        """

        if stream_index < 0:
            raise ValueError("stream_index must be a non-negative integer.")

        observation_shape = transition.observation.shape
        # All streams use the same actor and critic; their input shapes must
        # match.
        if (
            self._observation_shape is not None
            and observation_shape != self._observation_shape
        ):
            raise ValueError(
                "Transition observation shape "
                f"{observation_shape} does not match the expected "
                f"observation shape {self._observation_shape}."
            )

        self.__validate_transition_order(stream_index, transition)
        # Validate before mutation so rejection leaves memory intact.
        if self._observation_shape is None:
            self._observation_shape = observation_shape
        self._transitions_by_stream.setdefault(stream_index, []).append(
            transition
        )
        self._transition_count += 1

    def __validate_transition_order(
        self,
        stream_index: int,
        transition: Transition,
    ) -> None:
        """Validate episode and step continuity for one stream.

        Parameters
        ----------
        stream_index:
            Identifier of the stream whose latest transition is checked.
        transition:
            Candidate transition to validate.

        Returns
        -------
        None
        """

        stream_transitions = self._transitions_by_stream.get(stream_index)
        if not stream_transitions:
            if transition.step != 0:
                raise ValueError(
                    f"The first transition for stream {stream_index} "
                    "must use step 0."
                )
            return

        previous = stream_transitions[-1]
        if transition.episode == previous.episode:
            if previous.done:
                raise ValueError(
                    f"Transition for stream {stream_index} continues "
                    "an episode after its terminal transition."
                )
            if transition.step != previous.step + 1:
                raise ValueError(
                    f"Transition for stream {stream_index} must use "
                    f"step {previous.step + 1} within episode "
                    f"{previous.episode}."
                )
            return

        if not previous.done:
            raise ValueError(
                f"Transition for stream {stream_index} starts episode "
                f"{transition.episode} before episode {previous.episode} "
                "is terminal."
            )

        expected_episode = previous.episode + 1
        if transition.episode != expected_episode:
            raise ValueError(
                f"Transition for stream {stream_index} must start episode "
                f"{expected_episode} after episode {previous.episode}."
            )
        if transition.step != 0:
            raise ValueError(
                f"The first transition of episode {transition.episode} "
                f"for stream {stream_index} must use step 0."
            )

    def get_episode_statistics(self) -> Optional[EpisodeStatistics]:
        """Calculate mean reward and length for completed stored episodes.

        Returns
        -------
        Optional[EpisodeStatistics]
            Statistics for completed episodes, or ``None`` when none is
            available in the current rollout.
        """

        completed_rewards: list[float] = []
        completed_steps: list[int] = []

        for transitions in self._transitions_by_stream.values():
            episode_reward = 0.0
            episode_steps = 0

            for transition in transitions:
                episode_reward += transition.reward
                episode_steps += 1

                if transition.done:
                    # Open episodes are not complete episode statistics yet.
                    completed_rewards.append(episode_reward)
                    completed_steps.append(episode_steps)
                    episode_reward = 0.0
                    episode_steps = 0

        if not completed_rewards:
            return None

        return EpisodeStatistics(
            mean_episode_reward=float(np.mean(completed_rewards)),
            mean_episode_steps=float(np.mean(completed_steps)),
            completed_episode_count=len(completed_rewards),
        )

    def create_training_dataset(
        self,
        batch_size: int,
        bootstrap_values: dict[int, float],
    ) -> tf.data.Dataset:
        """Calculate GAE once and build a shuffled TensorFlow mini-batch dataset.

        Parameters
        ----------
        batch_size:
            Maximum number of transitions in each returned mini-batch.
        bootstrap_values:
            State-value estimates for streams whose final transition is
            non-terminal.

        Returns
        -------
        tf.data.Dataset
            A non-destructive dataset of ``TrainingBatch`` instances.
        """

        if self._transition_count == 0:
            raise ValueError(
                "Cannot create a training dataset from empty memory."
            )
        if batch_size <= 0:
            raise ValueError("batch_size must be a positive integer.")

        training_data = self.__collect_training_data(bootstrap_values)
        training_batch = self.__create_training_batch(training_data)
        return self.__create_dataset(training_batch, batch_size)

    def __get_bootstrap_value(
        self,
        stream_index: int,
        transitions: list[Transition],
        bootstrap_values: dict[int, float],
    ) -> float:
        """Return the terminal or supplied bootstrap value for one stream.

        Parameters
        ----------
        stream_index:
            Identifier of the stream being processed.
        transitions:
            Ordered transitions stored for that stream.
        bootstrap_values:
            Value estimates supplied for non-terminal stream endings.

        Returns
        -------
        float
            Zero for terminal endings or the supplied final-state value.
        """

        # A terminal state has no continuation value. Open rollouts need the
        # critic's value estimate for the next state.
        if transitions[-1].done:
            return 0.0
        if stream_index not in bootstrap_values:
            raise ValueError(
                "Missing bootstrap value for non-terminal "
                f"stream {stream_index}."
            )
        return float(bootstrap_values[stream_index])

    def __calculate_stream_targets(
        self,
        transitions: list[Transition],
        next_value: float,
    ) -> tuple[list[float], list[float]]:
        """Calculate returns and GAE values for one ordered stream.

        Parameters
        ----------
        transitions:
            Ordered transitions from one interaction stream.
        next_value:
            Terminal zero or the bootstrap value after the final transition.

        Returns
        -------
        tuple[list[float], list[float]]
            Per-transition returns and unnormalized advantages.
        """

        next_gae = 0.0
        stream_returns = [0.0] * len(transitions)
        stream_advantages = [0.0] * len(transitions)

        # Reverse traversal makes the next transition's value and GAE
        # available.
        for index in range(len(transitions) - 1, -1, -1):
            transition = transitions[index]
            # A terminal transition cuts off bootstrapping and GAE recursion.
            non_terminal = 0.0 if transition.done else 1.0
            delta = (
                transition.reward
                + self._gamma * next_value * non_terminal
                - transition.value
            )
            gae = (
                delta
                + self._gamma
                * self._gae_lambda
                * non_terminal
                * next_gae
            )

            stream_advantages[index] = gae
            stream_returns[index] = gae + transition.value
            next_value = transition.value
            next_gae = gae

        return stream_returns, stream_advantages

    def __collect_training_data(
        self,
        bootstrap_values: dict[int, float],
    ) -> tuple[
        list[np.ndarray],
        list[float],
        list[float],
        list[float],
        list[float],
    ]:
        """Collect raw sample fields and calculated targets across streams.

        Parameters
        ----------
        bootstrap_values:
            Value estimates supplied for non-terminal stream endings.

        Returns
        -------
        tuple
            Observations, actions, old log probabilities, returns, and raw
            advantages in their stored sample order.
        """

        observations: list[np.ndarray] = []
        actions: list[float] = []
        old_log_probabilities: list[float] = []
        returns: list[float] = []
        advantages: list[float] = []

        # Compute targets per stream; GAE must not cross trajectory boundaries.
        for stream_index, transitions in self._transitions_by_stream.items():
            next_value = self.__get_bootstrap_value(
                stream_index,
                transitions,
                bootstrap_values,
            )
            stream_returns, stream_advantages = (
                self.__calculate_stream_targets(transitions, next_value)
            )

            for transition, return_, advantage in zip(
                transitions,
                stream_returns,
                stream_advantages,
            ):
                observations.append(transition.observation)
                actions.append(transition.action)
                old_log_probabilities.append(
                    transition.adjusted_log_probability
                )
                returns.append(return_)
                advantages.append(advantage)

        return (
            observations,
            actions,
            old_log_probabilities,
            returns,
            advantages,
        )

    def __create_training_batch(
        self,
        training_data: tuple[
            list[np.ndarray],
            list[float],
            list[float],
            list[float],
            list[float],
        ],
    ) -> TrainingBatch:
        """Convert collected samples into normalized TensorFlow tensors.

        Parameters
        ----------
        training_data:
            Raw observations, actions, old log probabilities, returns, and
            advantages collected from all streams.

        Returns
        -------
        TrainingBatch
            TensorFlow tensors ready for Dataset batching.
        """

        (
            observations,
            actions,
            old_log_probabilities,
            returns,
            advantages,
        ) = training_data
        # Normalize over the rollout before it is shuffled into mini-batches.
        advantages_array = np.asarray(advantages, dtype=np.float32)
        normalized_advantages = (
            advantages_array - np.mean(advantages_array)
        ) / (np.std(advantages_array) + 1e-8)

        training_batch = TrainingBatch(
            observations=tf.convert_to_tensor(
                np.stack(observations).astype(np.float32, copy=False)
            ),
            actions=tf.convert_to_tensor(
                np.asarray(actions, dtype=np.float32)
            ),
            old_log_probabilities=tf.convert_to_tensor(
                np.asarray(old_log_probabilities, dtype=np.float32)
            ),
            returns=tf.convert_to_tensor(
                np.asarray(returns, dtype=np.float32)
            ),
            normalized_advantages=tf.convert_to_tensor(
                normalized_advantages,
                dtype=tf.float32,
            ),
        )

        return training_batch

    def __create_dataset(
        self,
        training_batch: TrainingBatch,
        batch_size: int,
    ) -> tf.data.Dataset:
        """Build a shuffled, reusable, non-dropping mini-batch pipeline.

        Parameters
        ----------
        training_batch:
            TensorFlow tensors containing one complete rollout dataset.
        batch_size:
            Maximum number of samples per mini-batch.

        Returns
        -------
        tf.data.Dataset
            Shuffled and prefetched batches that retain a smaller final batch.
        """

        # Each PPO epoch gets a fresh shuffle; keep a smaller final batch.
        return (
            tf.data.Dataset.from_tensor_slices(training_batch)
            .shuffle(
                buffer_size=self._transition_count,
                reshuffle_each_iteration=True,
            )
            .batch(batch_size, drop_remainder=False)
            .prefetch(tf.data.AUTOTUNE)
        )

    def is_ready_for_training(self) -> bool:
        """Return whether enough transitions are stored for an update.

        Returns
        -------
        bool
            ``True`` when the configured transition threshold is reached.
        """

        return (
            self._transition_count
            >= self._training_transition_threshold
        )

    def clear_memory(self) -> None:
        """Remove stored transitions and reset the inferred observation shape.

        Returns
        -------
        None
        """

        self._transitions_by_stream.clear()
        self._transition_count = 0
        # The observation shape is inferred from stored data, so reset it too.
        self._observation_shape = None

################################################################################
# Functions
################################################################################

################################################################################
# Main
################################################################################
