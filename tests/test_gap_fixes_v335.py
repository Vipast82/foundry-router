"""v0.181.335: router-side fixes from the factory gap audit (release 1)."""
from foundry_router import slot_pool as SP


def test_a_slot_move_reads_the_merged_roblox_settings():
    """A [roblox] table holding one key no longer hides [animaluprising]'s test ids."""
    class Svc:
        class automation:
            @staticmethod
            def deployed(p):
                return {"doc": {"settings": {
                    "roblox": {"studio_sync": "mcp_push", "test_universe_id": 22},
                    "animaluprising": {"test_place_id": 11, "test_universe_id": 99,
                                       "never_publish_place_ids": [5]}}}}
    m = {"name": "slot-2", "slot": "slot-2", "host": "studio@h", "os": "linux"}
    out = SP.settings_for(Svc, m, {"host": "studio@h", "container": "studio-slot"}, "game")
    assert out["place_id"] == 11 and out["universe_id"] == 22      # [roblox] wins a key
    assert out["rojo_never_place_ids"] == [5]
