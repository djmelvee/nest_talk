import grpc, pytest
@pytest.fixture(autouse=True, scope="session")
def _grpc_thread():
    """gRPC keeps one poller thread per process; start it before the leak check."""
    grpc.aio.init_grpc_aio()
    yield
