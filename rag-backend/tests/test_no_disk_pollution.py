import os

def test_importing_the_app_does_not_create_chroma_db_in_the_project():
    chroma_path = os.path.join(os.getcwd(), "chroma_db")
    existed_before = os.path.exists(chroma_path)
    import app.rag_service
    if not existed_before:
        assert not os.path.exists(chroma_path)