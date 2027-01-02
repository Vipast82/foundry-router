"""What one test file leaves in the process does not reach the next one (conftest._nobody_is_asking_any_more)."""
import textwrap

pytest_plugins = ["pytester"]


def test_a_router_and_a_caller_that_are_left_are_gone_for_the_next_file(pytester):
    # the conftest that runs already: loaded a second time, its guards of the whole run would wrap themselves
    pytester.makepyfile(
        test_a=textwrap.dedent("""
            from tests.conftest import _nobody_is_asking_any_more                              # noqa: F401
            from foundry_router import agent_guard, client_auth, client_keys, request_context, user_access
            def test_leaves_all_of_it():
                agent_guard.install(object())
                client_auth._client.set({"client_id": "x"})
                request_context.pin_backend("two")
                user_access._ASKED.set("garden")
                client_keys.activity.client_seen("slot-2", "192.0.2.7", "a test")
                client_keys.activity.key_rejected("made-up-example", "/v1/models", "192.0.2.7", "a test", "unknown")
                client_keys.activity.keyless_call("192.0.2.7", "a test")
            """),
        test_b="""
            from foundry_router import agent_guard, client_auth, client_keys, request_context, user_access
            def test_finds_nothing():
                assert agent_guard._SVC is None and client_auth.current() == {"client_id": "anonymous"}
                assert request_context.backend_pin() is None and user_access._ASKED.get() == ""
                assert client_keys.activity.snapshot() == {"seen": {}, "rejected": []} and client_keys.activity.keyless_media() == []
            """)
    pytester.runpytest_inprocess("-q", "-p", "no:cacheprovider").assert_outcomes(passed=2)
