"""A LightGBM multiclass model as the `risk-model.v2` file carries it, evaluated with numpy.

The file holds the trees as parallel arrays (docs/track-a/risk-distribution.md): per node a feature index, a
threshold, the direction of a missing value and two children; a child `>= 0` is an internal node and a child `< 0` is
the leaf `-1 - child`. A row goes left when `x <= threshold`, a missing value (NaN) goes where `default_left` says. The
raw score of class `c` is the sum of the leaf values of the trees of class `c` and the probabilities are the softmax of
the raw scores. A tree with a single leaf has no node and just returns its value.

All trees are laid out in one set of arrays and every leaf points to itself, so a batch of rows walks all trees at the
same time with a fixed number of steps (the depth of the deepest tree) and no per-row branching.

The model file is restricted like the data it was trained on, so no error here quotes anything from it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

MODEL_TYPE = "lgbm-multiclass"
N_CLASS = 20
MAX_TREES = 200_000
_TARGET_STEP_ELEMENTS = 1 << 19  # rows x trees walked together: sized to stay in cache, not to be tuned
_TREE_KEYS = {"class", "split_feature", "threshold", "default_left", "left_child", "right_child", "leaf_value"}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        return False


def _sequence(tree: Mapping[str, Any], key: str, check, what: str, index: int) -> list:
    values = tree.get(key)
    if not isinstance(values, list) or not all(check(v) for v in values):
        raise ValueError(f"tree {index}: {key} must be a list of {what}")
    return values


class LgbmMulticlass:
    """The trees of a `lgbm-multiclass` payload. Build it with `from_payload`."""

    def __init__(
        self,
        features: tuple[str, ...],
        *,
        roots: np.ndarray,
        feature: np.ndarray,
        threshold: np.ndarray,
        default_left: np.ndarray,
        left: np.ndarray,
        right: np.ndarray,
        leaf_value: np.ndarray,
        tree_class: np.ndarray,
        depth: int,
        used: frozenset[str],
    ) -> None:
        self.features = features
        self.n_class = N_CLASS
        self.n_trees = len(roots)
        self.max_depth = depth
        self.used_features = used  # the features at least one tree splits on
        self._roots, self._threshold = roots, threshold
        # A node reads its feature from the first half of a row's doubled columns (a missing value there is +inf, so it
        # goes right) or from the second half (-inf, left): the missing value's direction is in the column.
        self._column = feature + np.where(default_left, len(features), 0)
        self._leaf_value = leaf_value
        self._children = np.stack([right, left], axis=1).ravel()  # [2 * node + went_left]: one gather picks the child
        # Trees sorted by class, so that a class is a contiguous run and its sum is one reduction per row.
        order = np.argsort(tree_class, kind="stable")
        self._roots = roots[order]
        sorted_class = tree_class[order]
        self._present, self._starts = np.unique(sorted_class, return_index=True)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> LgbmMulticlass:
        """Parse and validate a payload. Raises `ValueError` without quoting it."""
        if not isinstance(payload, Mapping) or set(payload) != {"n_class", "features", "trees"}:
            raise ValueError("the model payload must be {n_class, features, trees}")
        if payload["n_class"] != N_CLASS or not _is_int(payload["n_class"]):
            raise ValueError(f"the model must have {N_CLASS} classes")
        names = payload["features"]
        if not isinstance(names, list) or not names or not all(isinstance(n, str) and n for n in names) or len(set(names)) != len(names):
            raise ValueError("model features must be a non-empty list of distinct names")
        trees = payload["trees"]
        if not isinstance(trees, list) or not 0 < len(trees) <= MAX_TREES:
            raise ValueError(f"the model must have 1 to {MAX_TREES} trees")
        width = len(names)

        roots: list[int] = []
        feature: list[np.ndarray] = []
        threshold: list[np.ndarray] = []
        default_left: list[np.ndarray] = []
        left: list[np.ndarray] = []
        right: list[np.ndarray] = []
        leaf_value: list[np.ndarray] = []
        tree_class: list[int] = []
        used: set[int] = set()
        depth, base = 0, 0
        for index, tree in enumerate(trees):
            if not isinstance(tree, Mapping) or set(tree) != _TREE_KEYS:
                raise ValueError(f"tree {index}: it must have exactly the keys of a tree")
            klass = tree["class"]
            if not _is_int(klass) or not 0 <= klass < N_CLASS:
                raise ValueError(f"tree {index}: class must be an integer from 0 to {N_CLASS - 1}")
            split = _sequence(tree, "split_feature", _is_int, "integers", index)
            thresholds = _sequence(tree, "threshold", _is_number, "finite numbers", index)
            defaults = _sequence(tree, "default_left", lambda v: v in (0, 1) and not isinstance(v, bool | float), "0 or 1", index)
            lefts = _sequence(tree, "left_child", _is_int, "integers", index)
            rights = _sequence(tree, "right_child", _is_int, "integers", index)
            leaves = _sequence(tree, "leaf_value", _is_number, "finite numbers", index)
            nodes = len(split)
            if not len(thresholds) == len(defaults) == len(lefts) == len(rights) == nodes:
                raise ValueError(f"tree {index}: the node arrays differ in length")
            if len(leaves) != nodes + 1:
                raise ValueError(f"tree {index}: a tree with {nodes} nodes has {nodes + 1} leaves")
            if any(not 0 <= f < width for f in split):
                raise ValueError(f"tree {index}: a split feature is outside the model's features")
            tree_depth = _check_shape(index, nodes, lefts, rights)
            depth = max(depth, tree_depth)
            used.update(split)

            total = nodes + len(leaves)
            ids = np.arange(base, base + total)
            leaf_ids = ids[nodes:]
            node_left = np.array([base + c if c >= 0 else base + nodes + (-1 - c) for c in lefts], dtype=np.int64)
            node_right = np.array([base + c if c >= 0 else base + nodes + (-1 - c) for c in rights], dtype=np.int64)
            feature.append(np.concatenate([np.array(split, dtype=np.int64), np.zeros(len(leaves), dtype=np.int64)]))
            # A leaf is a node that sends every row, missing or not, to itself.
            threshold.append(np.concatenate([np.array(thresholds, dtype=np.float64), np.full(len(leaves), np.inf)]))
            default_left.append(np.concatenate([np.array(defaults, dtype=bool), np.ones(len(leaves), dtype=bool)]))
            left.append(np.concatenate([node_left, leaf_ids]))
            right.append(np.concatenate([node_right, leaf_ids]))
            leaf_value.append(np.concatenate([np.zeros(nodes), np.array(leaves, dtype=np.float64)]))
            roots.append(base)
            tree_class.append(klass)
            base += total

        return cls(
            tuple(names),
            roots=np.array(roots, dtype=np.int64),
            feature=np.concatenate(feature),
            threshold=np.concatenate(threshold),
            default_left=np.concatenate(default_left),
            left=np.concatenate(left),
            right=np.concatenate(right),
            leaf_value=np.concatenate(leaf_value),
            tree_class=np.array(tree_class, dtype=np.int64),
            depth=depth,
            used=frozenset(names[i] for i in used),
        )

    def raw_scores(self, matrix: np.ndarray) -> np.ndarray:
        """The sum of the leaf values per class, shape (rows, 20). `matrix` has one column per model feature (in
        `features` order), NaN for a value that is missing."""
        x = self._matrix(matrix)
        rows = x.shape[0]
        scores = np.zeros((rows, self.n_class))
        if rows == 0:
            return scores
        step = max(1, _TARGET_STEP_ELEMENTS // self.n_trees)
        width = 2 * x.shape[1]
        for start in range(0, rows, step):
            block = x[start : start + step]
            m = block.shape[0]
            flat = np.hstack([np.where(np.isnan(block), np.inf, block), np.where(np.isnan(block), -np.inf, block)]).ravel()
            offsets = (np.arange(m, dtype=np.int64) * width)[:, None]
            node = np.broadcast_to(self._roots, (m, self.n_trees)).copy()
            for _ in range(self.max_depth):
                go_left = flat[offsets + self._column[node]] <= self._threshold[node]
                node = self._children[2 * node + go_left]
            leaves = self._leaf_value[node]
            scores[start : start + m, self._present] = np.add.reduceat(leaves, self._starts, axis=1)
        return scores

    def predict_proba(self, matrix: np.ndarray) -> np.ndarray:
        """The class probabilities, shape (rows, 20): the softmax of `raw_scores`."""
        scores = self.raw_scores(matrix)
        if scores.shape[0]:
            scores -= scores.max(axis=1, keepdims=True)
            np.exp(scores, out=scores)
            scores /= scores.sum(axis=1, keepdims=True)
        return scores

    def _matrix(self, matrix: np.ndarray | Sequence[Sequence[float]]) -> np.ndarray:
        x = np.ascontiguousarray(matrix, dtype=np.float64)
        if x.ndim != 2 or x.shape[1] != len(self.features):
            raise ValueError(f"the matrix must have {len(self.features)} columns, one per model feature")
        return x


def _check_shape(index: int, nodes: int, lefts: list[int], rights: list[int]) -> int:
    """Check the children make one tree rooted at node 0 and return its depth in steps from the root to a leaf."""
    if nodes == 0:
        return 0
    leaves = nodes + 1
    seen_nodes: set[int] = set()
    seen_leaves: set[int] = set()
    for child in (*lefts, *rights):
        if child >= 0:
            if not 1 <= child < nodes or child in seen_nodes:
                raise ValueError(f"tree {index}: the children do not make a tree")
            seen_nodes.add(child)
        else:
            leaf = -1 - child
            if leaf >= leaves or leaf in seen_leaves:
                raise ValueError(f"tree {index}: the children do not make a tree")
            seen_leaves.add(leaf)
    # Every node but the root and every leaf has exactly one parent; a cycle cut off from the root would pass that,
    # so walk from the root.
    depth, reached, level = 0, 1, [0]
    while level:
        following = []
        for node in level:
            for child in (lefts[node], rights[node]):
                if child >= 0:
                    following.append(child)
        if following:
            depth += 1
            reached += len(following)
        level = following
    if reached != nodes:
        raise ValueError(f"tree {index}: the children do not make a tree")
    return depth + 1
