:param kgVersion => "kg-v1-3316b40e76112304ccd0"
:param namespace => "ceramic_shop_chatbot_domain"

// Tổng thể, giới hạn trực quan 120 dòng.
MATCH p=(e:CDKGEntity)<-[:SUBJECT]-(c:CDKGClaim)-[:SUPPORTED_BY]->(:CDKGChunk)<-[:HAS_CHUNK]-(:CDKGSource)
WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion RETURN p LIMIT 120;

// Đổi $topic giữa K01 và K05.
:param topic => "K01"
MATCH p=(e:CDKGEntity)<-[:SUBJECT]-(c:CDKGClaim)-[:SUPPORTED_BY]->(chunk:CDKGChunk)
WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND $topic IN chunk.topics RETURN p LIMIT 80;

// ceramic_type
:param entity => "CeramicType:bone-china"
:param limit => 6
MATCH (e:CDKGEntity)<-[:SUBJECT]-(claim:CDKGClaim)
OPTIONAL MATCH (claim)-[:OBJECT]->(obj:CDKGEntity)
WITH e, claim, obj WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND (e.entityId = $entity)

MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)


RETURN e.entityId AS entity, claim.predicate AS relation, obj.entityId AS object,
       claim.valueJson AS valueJson, claim.claimId AS claimId, claim.statement AS statement,
       claim.claimType AS claimType, claim.polarity AS polarity, claim.scope AS scope,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, claim.claimId, source.sourceId, chunk.chunkId LIMIT $limit;

// glaze_care
:param entity => "Glaze:glaze"
:param limit => 6
MATCH (e:CDKGEntity)<-[:SUBJECT]-(claim:CDKGClaim)
OPTIONAL MATCH (claim)-[:OBJECT]->(obj:CDKGEntity)
WITH e, claim, obj WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND (e.entityId = $entity AND claim.predicate = 'HAS_CARE_INSTRUCTION')

MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)


RETURN e.entityId AS entity, claim.predicate AS relation, obj.entityId AS object,
       claim.valueJson AS valueJson, claim.claimId AS claimId, claim.statement AS statement,
       claim.claimType AS claimType, claim.polarity AS polarity, claim.scope AS scope,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, claim.claimId, source.sourceId, chunk.chunkId LIMIT $limit;

// style
:param entity => "Style:modern"
:param limit => 10
MATCH (e:CDKGEntity)<-[:SUBJECT]-(claim:CDKGClaim)
OPTIONAL MATCH (claim)-[:OBJECT]->(obj:CDKGEntity)
WITH e, claim, obj WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND ((obj.entityId = $entity OR e.entityId = $entity) AND claim.claimType = 'recommendation')

MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)


RETURN e.entityId AS entity, claim.predicate AS relation, obj.entityId AS object,
       claim.valueJson AS valueJson, claim.claimId AS claimId, claim.statement AS statement,
       claim.claimType AS claimType, claim.polarity AS polarity, claim.scope AS scope,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, claim.claimId, source.sourceId, chunk.chunkId LIMIT $limit;

// selection
:param entity => "Usage:cup-selection"
:param limit => 6
MATCH (e:CDKGEntity)<-[:SUBJECT]-(claim:CDKGClaim)
OPTIONAL MATCH (claim)-[:OBJECT]->(obj:CDKGEntity)
WITH e, claim, obj WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND (e.entityId = $entity AND claim.predicate = 'HAS_SELECTION_CRITERION')

MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)


RETURN e.entityId AS entity, claim.predicate AS relation, obj.entityId AS object,
       claim.valueJson AS valueJson, claim.claimId AS claimId, claim.statement AS statement,
       claim.claimType AS claimType, claim.polarity AS polarity, claim.scope AS scope,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, claim.claimId, source.sourceId, chunk.chunkId LIMIT $limit;

// five_elements
:param entity => "Element:wood"
:param limit => 18
MATCH (e:CDKGEntity)<-[:SUBJECT]-(claim:CDKGClaim)
OPTIONAL MATCH (claim)-[:OBJECT]->(obj:CDKGEntity)
WITH e, claim, obj WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND (e.entityId = $entity AND claim.predicate IN ['GENERATES','CONTROLS','HAS_COLOR_CORRESPONDENCE'])

MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)


RETURN e.entityId AS entity, claim.predicate AS relation, obj.entityId AS object,
       claim.valueJson AS valueJson, claim.claimId AS claimId, claim.statement AS statement,
       claim.claimType AS claimType, claim.polarity AS polarity, claim.scope AS scope,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, claim.claimId, source.sourceId, chunk.chunkId LIMIT $limit;

// trace_evidence
:param entity => "CeramicType:stoneware"
:param limit => 8
MATCH (e:CDKGEntity)<-[:SUBJECT]-(claim:CDKGClaim)
OPTIONAL MATCH (claim)-[:OBJECT]->(obj:CDKGEntity)
WITH e, claim, obj WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND (e.entityId = $entity)

MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)


RETURN e.entityId AS entity, claim.predicate AS relation, obj.entityId AS object,
       claim.valueJson AS valueJson, claim.claimId AS claimId, claim.statement AS statement,
       claim.claimType AS claimType, claim.polarity AS polarity, claim.scope AS scope,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, claim.claimId, source.sourceId, chunk.chunkId LIMIT $limit;

// multisource
:param limit => 12
MATCH (e:CDKGEntity)<-[:SUBJECT]-(claim:CDKGClaim)
OPTIONAL MATCH (claim)-[:OBJECT]->(obj:CDKGEntity)
WITH e, claim, obj WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND (size(claim.evidenceSourceIds) > 1)

MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)


RETURN e.entityId AS entity, claim.predicate AS relation, obj.entityId AS object,
       claim.valueJson AS valueJson, claim.claimId AS claimId, claim.statement AS statement,
       claim.claimType AS claimType, claim.polarity AS polarity, claim.scope AS scope,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, claim.claimId, source.sourceId, chunk.chunkId LIMIT $limit;

// nap_am_chain
:param entity => "CanChi:giap-ty"
:param limit => 12
MATCH (e:CDKGCanChi)<-[:SUBJECT]-(first:CDKGClaim)-[:OBJECT]->(nap:CDKGNapAm)
      <-[:SUBJECT]-(second:CDKGClaim)-[:OBJECT]->(element:CDKGElement)
WHERE e.namespace = $namespace AND e.kgVersion = $kgVersion AND e.entityId = $entity
  AND first.predicate = 'HAS_NAP_AM' AND second.predicate = 'HAS_ELEMENT'
UNWIND [first, second] AS claim
MATCH (claim)-[ev:SUPPORTED_BY]->(chunk:CDKGChunk)<-[:HAS_CHUNK]-(source:CDKGSource)
RETURN e.entityId AS entity, nap.entityId AS napAm, element.entityId AS element,
       claim.predicate AS relation, claim.claimId AS claimId, claim.statement AS statement,
       claim.conditions AS conditions, claim.answerConstraints AS answerConstraints,
       claim.scope AS scope, chunk.chunkId AS chunkId, source.sourceId AS sourceId, ev.locatorsJson AS locators
ORDER BY claim.predicate, chunk.chunkId LIMIT $limit;
