from neo4j import GraphDatabase
from dotenv import load_dotenv
import os
def connect_to_db():
    """
    Makes connection to Neo4J graph database
    """
    load_dotenv()

    # Get configuration values
    URI = os.getenv("NEO4J_URI")
    USERNAME = os.getenv("NEO4J_USERNAME")
    PASSWORD = os.getenv("NEO4J_PASSWORD")
    try:
        driver = GraphDatabase.driver(URI,auth=(USERNAME,PASSWORD))
        driver.verify_connectivity()
        print("Connection succeeded")
        return driver
    except Exception as e:
        print("Connection failed")
        raise e
