import os


def test_importing_the_app_does_not_create_chroma_db_in_the_project():
    import app.rag_service  # noqa: F401  (import is the point of this test)

    assert not os.path.exists(os.path.join(os.getcwd(), "chroma_db"))
