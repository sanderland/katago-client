from katago_client import JsonKataGoClient


class MoveStub:
    def __init__(self, gtp: str, player: str):
        self._gtp = gtp
        self.player = player

    def gtp(self):
        return self._gtp


class NodeStub:
    def __init__(self):
        self.moves = []
        self.placements = []
        self.clear_placements = []
        self.next_player = "B"
        self.board_size = (19, 19)
        self.komi = 6.5
        self.ruleset = "jp"
        self.analysis = {"moves": {}}
        self.analysis_visits_requested = 0
        self.initial_player = "B"
        self.nodes_from_root = [self]


def test_get_rules_handles_json():
    assert JsonKataGoClient.get_rules('{"suicide": true}') == {"suicide": True}


def test_build_analysis_query():
    client = JsonKataGoClient(["katago"], {"max_visits": 500, "_enable_ownership": True}, auto_start=False)
    node = NodeStub()
    node.moves = [MoveStub("Q16", "B")]
    query = client.build_analysis_query(node, include_policy=False)
    assert query["rules"] == "japanese"
    assert query["moves"] == [["B", "Q16"]]
    assert query["includeOwnership"] is True
    assert query["includePolicy"] is False
