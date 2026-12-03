from collections import Counter
import unittest

from scripts.migrate_neo4j_aura import IDENTITIES, compatible, digest, missing_data, schema_plan


def graph(nodes, edges=None):
    return nodes, Counter(edges or {}), {}


class AuraMigrationTest(unittest.TestCase):
    def setUp(self):
        self.start = ("CDKGNode", "start")
        self.end = ("CPKGNode", "end")
        self.nodes = {self.start: (["CDKGNode"], {"key": "start", "embedding": [0.1, 0.2]}),
                      self.end: (["CPKGNode"], {"key": "end"})}
        self.edge = (self.start, "MAPS_TO", self.end, "{}")
        self.source = graph(self.nodes, {self.edge: 2})

    def test_rerun_is_noop_and_parallel_edges_are_counted(self):
        self.assertEqual(missing_data(self.source, self.source), (set(), Counter()))
        self.assertEqual(missing_data(self.source, graph(self.nodes, {self.edge: 1})),
                         (set(), Counter({self.edge: 1})))
        self.assertEqual(digest(self.source), digest(graph(dict(reversed(list(self.nodes.items()))), {self.edge: 2})))

    def test_conflicting_properties_or_scoped_nodes_abort(self):
        with self.assertRaisesRegex(ValueError, "collides"):
            missing_data(self.source, graph({self.start: (["CDKGNode"], {"key": "start"})}))
        with self.assertRaisesRegex(ValueError, "additional nodes"):
            missing_data(self.source, graph({("CDKGNode", "other"): (["CDKGNode"], {"key": "other"})}))
        with self.assertRaisesRegex(ValueError, "relationships conflict"):
            missing_data(self.source, graph(self.nodes, {self.edge: 3}))

    def test_lookup_names_may_differ_but_vector_settings_must_match(self):
        constraints = [
            {"name": label, "type": "UNIQUENESS", "entityType": "NODE", "labelsOrTypes": [label],
             "properties": [key], "createStatement": "CREATE CONSTRAINT"}
            for label, key in IDENTITIES.items()
        ]
        lookup = {"name": "local_lookup", "type": "LOOKUP", "entityType": "NODE",
                  "properties": None, "labelsOrTypes": None, "owningConstraint": None}
        vector = {"name": "domain_index", "type": "VECTOR", "entityType": "NODE", "owningConstraint": None,
                  "properties": ["embedding"], "labelsOrTypes": ["DomainVectorChunk"],
                  "options": {"indexConfig": {"vector.dimensions": 768}}}
        source = constraints, [lookup, vector]
        self.assertEqual(schema_plan(source, (constraints, [lookup | {"name": "aura_lookup"}, vector])), [])
        inconsistent = vector | {"options": {"indexConfig": {"vector.dimensions": 384}}}
        with self.assertRaisesRegex(ValueError, "Conflicting Aura schema"):
            schema_plan(source, (constraints, [lookup, inconsistent]))

    def test_aura_constraint_and_quantization_metadata_are_compatible(self):
        local = {"type": "UNIQUENESS", "entityType": "NODE", "labelsOrTypes": ["CDKGNode"], "properties": ["key"]}
        self.assertTrue(compatible(local, local | {"type": "NODE_PROPERTY_UNIQUENESS"}))
        self.assertFalse(compatible(local, local | {"type": "NODE_KEY"}))
        vector = {"type": "VECTOR", "entityType": "NODE", "labelsOrTypes": ["DomainVectorChunk"],
                  "properties": ["embedding"]}
        local_config = {"vector.dimensions": 768, "vector.quantization.enabled": True}
        aura_config = {"vector.dimensions": 768, "vector.quantization.type": "BINARY"}
        self.assertTrue(compatible(vector | {"options": {"indexConfig": local_config}},
                                   vector | {"options": {"indexConfig": aura_config}}))
        self.assertFalse(compatible(vector | {"options": {"indexConfig": local_config}},
                                    vector | {"options": {"indexConfig": aura_config | {"vector.quantization.type": "NONE"}}}))
