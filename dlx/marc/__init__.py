"""dlx.marc"""

import time, re, json, threading, copy
from collections import Counter
from datetime import datetime
from warnings import warn
from xml.etree import ElementTree
import jsonschema
from bson import SON, Regex
from pymongo import ReturnDocument, UpdateOne, DeleteOne
from pymongo.collation import Collation
from dlx.config import Config
from dlx.db import DB
from dlx.file import File, Identifier
from dlx.marc.query import QueryDocument, Query, AtlasQuery, Condition, Or, Raw
from dlx.util import Table, Tokenizer
import logging

LOGGER = logging.getLogger()

### Exceptions

class AuthException(Exception):
    pass

class InvalidAuthXref(AuthException):
    def __init__(self, rtype, tag, code, xref):
        super().__init__(f'xref (auth#) is invalid: {tag}, {code}, {xref}')

class InvalidAuthValue(AuthException):
    def __init__(self, rtype, tag, code, value):
        super().__init__(f'Invalid authority-controlled value: {tag}, {code}, "{value}"')

class AmbiguousAuthValue(AuthException):
    def __init__(self, rtype, tag, code, value):
        super().__init__(f'Authority-controlled value: {tag}, {code}, "{value}" is a header for multiple auth records. Use the xref instead')

class InvalidAuthField(AuthException):
    def __init__(self, rtype, tag, code):
        super().__init__(f'{tag}, {code} is an authority-controlled field')

class AuthInUse(Exception):
     def __init__(self):
        super().__init__('Can\'t delete Auth record because it is in use by other records')

### Decorators

class Decorators():
    def check_connected(method):
        def wrapper(*args, **kwargs):
            if not DB.connected:
                raise Exception('Must be connected to DB before exececuting this function')
                
            return method(*args, **kwargs)

        return wrapper

### Set classes

class MarcSet(): 
    """Handles sets of MARC records.

    Atrributes
    ----------
    records : iterable
    count : int
    """
    # constructors

    @classmethod
    @Decorators.check_connected
    def from_query(cls, *args, **kwargs):
        """Instatiates a MarcSet object from a Pymongo database query.

        Parameters
        ----------
        filter : (dict|bson.SON), dlx.marc.Query
            A valid Pymongo query filter against the database or a dlx.marc.Query object
        *args, **kwargs : 
            Passes all remaining arguments to `pymongo.collection.Collection.find())

        Returns
        -------
        MarcSet
        """
        self = cls()
        
        if isinstance(args[0], Query):
            for cond in args[0].conditions:
                #if not isinstance(cond, Or):
                cond.record_type = self.record_type

            args[0].record_type = self.record_type
            query = args[0].compile()
        elif isinstance(args[0], Condition):
            args[0].record_type = self.record_type
            query = args[0].compile()
        elif isinstance(args[0], (list, tuple)):
            conditions = args[0]
            
            for cond in conditions:
                if not isinstance(cond, Or):
                    cond.record_type = self.record_type

            query = Query(*conditions).compile()
        else:
            query = args[0]

        args = [query, *args[1:]]
        self.query_params = [args, kwargs]
        Marc = self.record_class
        ac = kwargs.pop('auth_control', False)

        if 'collation' not in kwargs and Config.marc_index_default_collation:
            #warn('Collation not set. Using default collation set in config')
            kwargs['collation'] = Config.marc_index_default_collation

        self.records = map(lambda r: Marc(r, auth_control=ac), self.handle.find(*args, **kwargs))

        return self

    @classmethod
    def from_aggregation(cls, *args, **kwargs):
        # the aggregation results must return valid Marc records
        self = cls()
        self.query_params = [args, kwargs]
        Marc = self.record_class
        ac = kwargs.pop('auth_control', False)
        self.records = map(lambda r: Marc(r, auth_control=ac), self.handle.aggregate(*args, **kwargs))

        return self

    @classmethod
    def from_ids(cls, ids):
        return cls.from_query({'_id' : {'$in': ids}})

    @classmethod
    def from_table(cls, table, auth_control=True, auth_flag=False, field_check=None):
        # does not support repeated subfield codes
        self = cls()
        self.records = []
        exceptions = []

        for temp_id in table.index.keys():
            record = cls().record_class()

            for field_name in table.index[temp_id].keys():
                instance = 0
                value = table.index[temp_id][field_name]

                if value == '':
                    continue

                match = re.match(r'^(([1-9]+)\.)?(\d{3})(\$)?([a-z0-9])', str(field_name))

                if match:
                    if match.group(1):
                        instance = int(match.group(2))
                        instance -= 1 # place numbers start at 1 in col headers instead of 0

                    tag, code = match.group(3), match.group(5)
                elif len(field_name) == 3 and field_name[0:2] == '00':
                    tag, code = field_name, None
                else:
                    exceptions.append('Invalid column header "{}"'.format(field_name))
                    continue

                if record.get_value(tag, code, address=[instance,0]):
                    exceptions.append('Column header {}.{}{} is repeated'.format(instance, tag, code))
                    continue

                if field_check and field_check == tag + (code or ''):
                    if self.record_class.find_one(Condition(tag, {code: value}).compile()):
                        exceptions.append('{}${}: "{}" is already in the system'.format(tag, code, value))
                        continue

                if record.get_field(tag, place=instance):
                    try:
                        record.set(tag, code, value, address=[instance], auth_control=auth_control)
                    except Exception as e:
                        exceptions.append(str(e))
                else:
                    try:
                        record.set(tag, code, value, address=['+'], auth_control=auth_control)
                    except Exception as e:
                        exceptions.append(str(e))

            self.records.append(record)

        if exceptions:
            raise Exception('\n\n' + '\n'.join(exceptions) + '\n')

        self.count = len(self.records)

        return self

    @classmethod
    def from_excel(cls, path, auth_control=True, auth_flag=False, field_check=None, date_format='%Y%m%d'):
        table = Table.from_excel(path, date_format=date_format)

        return cls.from_table(table, auth_control=auth_control, field_check=field_check)

    @classmethod
    def from_xml_raw(cls, root, *, auth_control=False):
        assert isinstance(root, ElementTree.Element)
        self = cls()
        
        i = 0

        for r in root.findall('record'):
            i += 1
            self.records.append(self.record_class.from_xml_raw(r, auth_control=auth_control))

        return self
        
    @classmethod
    def from_xml(cls, string, auth_control=False):
        return cls.from_xml_raw(ElementTree.fromstring(string))

    @classmethod
    def from_mrk(cls, string, *, auth_control=True):
        self = cls()

        for record in string.split('\n\n'):

            record = self.record_class.from_mrk(record, auth_control=auth_control)

            if isinstance(record, Marc) and len(record.fields) > 0: 
                self.records.append(record)

        return self
    
    # instance

    def __iter__(self): return self
    def __next__(self): return next(self.records) 

    def __init__(self):
        self.records = [] # records # can be any type of iterable

    @property
    def count(self):
        import types
        
        if isinstance(self.records, (map, types.GeneratorType)):
            args, kwargs = self.query_params

            if isinstance(args[0], list):
                # aggregation pipeline
                count_ag = args[0] + [{'$count': 'c'}]
                self._count = next(self.handle.aggregate(count_ag, **kwargs), {}).get('c') or 0
            else:
                # regular query document
                if args[0] or kwargs.get('skip') or kwargs.get('limit'):
                    kwargs.pop('sort', None) # remove sort param if exists. count doesn't work with sort
                    kwargs['collation'] = None if DB.database_name == 'testing' else Config.marc_index_default_collation # param not supported in mongomock as of 4.1.2
                    self._count = self.handle.count_documents(*args, **kwargs)
                else:
                    # no criteria
                    self._count = self.handle.estimated_document_count()

            return self._count
        else:
            return len(self.records)

    @count.setter
    def count(self, val):
        self._count = val

    def cache(self):
        self.records = list(self.records)
        return self

    def remove(self, id):
        pass

    # serializations

    def to_mrc(self, *, write_id=True):
        # todo: stream instead of queue in memory
        mrc = ''

        for record in self.records:
            mrc += record.to_mrc(write_id=write_id)

        return mrc

    def to_xml(self, *, xref_prefix='', write_id=True):
        # todo: stream instead of queue in memory
        root = ElementTree.Element('collection')

        for record in self.records:
            root.append(record.to_xml_raw(xref_prefix=xref_prefix, write_id=write_id))

        return ElementTree.tostring(root, encoding='utf-8').decode('utf-8')

    def to_mrk(self, *, write_id=True):
        return '\n'.join([r.to_mrk(write_id=write_id) for r in self.records])
        
    def to_str(self):
        return '\n'.join([r.to_str() for r in self.records])

    def to_excel(self, path):
        pass

    def to_table(self, *, write_id=True) -> Table:
        table = Table()

        for i, record in enumerate(self.records):
            # field names in the table header are the in the form of f{place}.{tag}${subfield_code}
            # each record is one table row
            i += 1
            
            if write_id:
                table.set(i, '1.001', str(record.id))
            elif field := record.get_field('001'):
                table.set(i, '1.001', field.value)
                # ignore any other controlfields

            for tag in [x for x in record.get_tags() if not re.match('00', x)]:
                for place, field in enumerate(record.get_fields(tag)):
                    place += 1

                    for subfield in field.subfields:
                        table.set(i, f'{place}.{field.tag}${subfield.code}', subfield.value)

        # sort the table header
        table.header = sorted(
            table.header, 
            key=lambda x: ( 
                (re.match('\d+\.(\w+)', x)).group(1), # sort by tag
                int(re.match('(\d+)\.', x).group(1)), # sort by prefix group
                (re.match('.*\$?(\w)?', x)).group(1) # sort by subfield code
            )
        )

        return table

    def to_csv(self, *, write_id=True) -> str:
        return self.to_table(write_id=write_id).to_csv()
    
    def to_tsv(self, *, write_id=True) -> str:
        return self.to_table(write_id=write_id).to_tsv()

class BibSet(MarcSet):
    def __init__(self, *args, **kwargs):
        self.handle = DB.bibs
        self.record_class = Bib
        self.record_type = 'bib'
        super().__init__(*args, **kwargs)

class AuthSet(MarcSet):
    def __init__(self, *args, **kwargs):
        self.handle = DB.auths
        self.record_class = Auth
        self.record_type = 'auth'
        super().__init__(*args, **kwargs)

### Record classes

class Marc(object):
    """Base class for MARC records (bibliographic and authority)."""

    @classmethod
    def _increment_ids(cls):
        """Increments the ID counter in the database."""
        return DB.handle().find_one_and_update(
            {'_id': 'counters'},
            {'$inc': {f'{cls.record_type}_id': 1}},
            upsert=True,
            return_document=ReturnDocument.AFTER
        ).get(f'{cls.record_type}_id', 1)

    @classmethod
    def max_id(cls):
        """Returns the maximum ID in use for this record type."""
        result = cls.handle().find_one(
            {},
            {'_id': 1},
            sort=[('_id', -1)]
        )
        return result['_id'] if result else 0

    @classmethod
    @Decorators.check_connected
    def handle(cls):
        """Returns the MongoDB collection handle for this record type."""
        return getattr(DB, f'{cls.record_type}s')

    @classmethod
    def match_id(cls, idx):
        """Deprecated - Find record by ID."""
        return cls.from_id(idx)

    @classmethod
    def from_id(cls, idx, *args, **kwargs):
        """Returns a Marc record from its ID."""
        doc = cls.handle().find_one({'_id': idx}, *args, **kwargs)
        return cls(doc) if doc else None

    @classmethod
    def match_ids(cls, *ids, **kwargs):
        """Deprecated - Find multiple records by IDs."""
        return cls.from_query({'_id': {'$in': ids}}, **kwargs)

    @classmethod
    def match(cls, *matchers, **kwargs):
        """Deprecated - Find records matching conditions."""
        return cls.from_query(*matchers, **kwargs)

    @classmethod
    def find(cls, *args, **kwargs):
        """Deprecated - Find records."""
        return cls.from_query(*args, **kwargs)

    @classmethod
    def find_one(cls, *args, **kwargs):
        """Deprecated - Find one record."""
        return cls.from_query(*args, **kwargs).records[0] if any(cls.from_query(*args, **kwargs).records) else None

    @classmethod
    def from_query(cls, *args, **kwargs):
        """Returns a MarcSet from a query."""
        return cls.set_class.from_query(*args, **kwargs)

    @classmethod
    def count_documents(cls, *args, **kwargs):
        """Deprecated - Count matching records."""
        return cls.handle().count_documents(*args, **kwargs)

    def __init__(self, doc={}, *, auth_control=False, **kwargs):
        """Initialize a MARC record."""
        self.fields = []
        self.id = doc.get('_id')
        self.parse(doc, auth_control=auth_control)

    @property
    def controlfields(self):
        """Returns all control fields (00X tags)."""
        return [f for f in self.fields if isinstance(f, Controlfield)]

    @property
    def datafields(self):
        """Returns all data fields (non-00X tags)."""
        return [f for f in self.fields if isinstance(f, Datafield)]

    def parse(self, doc, *, auth_control=False):
        """Parse a document into MARC fields."""
        if not doc:
            return

        for tag, value in doc.items():
            if tag == '_id':
                continue
            elif tag[0:2] == '00':
                self.fields.append(Controlfield(tag, value, self.record_type))
            else:
                field = Datafield.from_dict(
                    record_type=self.record_type,
                    tag=tag,
                    data=value,
                    auth_control=auth_control
                )
                self.fields.append(field)

    def get_fields(self, *tags):
        """Returns fields matching any of the given tags."""
        if not tags:
            return self.fields
        return [f for f in self.fields if f.tag in tags]

    def get_field(self, tag, place=0):
        """Returns a specific field by tag and position."""
        fields = self.get_fields(tag)
        return fields[place] if place < len(fields) else None

    def get_values(self, tag, *codes, **kwargs):
        """Returns values from subfields matching the codes."""
        field = self.get_field(tag, kwargs.get('place', 0))
        if not field or not isinstance(field, Datafield):
            return []
        return field.get_values(*codes)

    def get_value(self, tag, code=None, *, address=[0, 0], language=None):
        """Returns a specific subfield value."""
        field = self.get_field(tag, address[0])
        if not field:
            return ''
        if isinstance(field, Controlfield):
            return field.value
        return field.get_value(code, place=address[1]) if code else ''

    def get_tags(self):
        """Returns all tags present in the record."""
        return sorted(set(f.tag for f in self.fields))

    def get_xrefs(self, *tags):
        """Returns all xrefs in the specified fields."""
        xrefs = []
        for field in self.get_fields(*tags or self.get_tags()):
            if isinstance(field, Datafield):
                xrefs.extend(field.get_xrefs())
        return xrefs

    def get_xref(self, tag, code, address=None):
        """Returns a specific xref."""
        field = self.get_field(tag, address[0] if address else 0)
        return field.get_xref(code) if field else None

    def get_subfield(self, tag, code, address=None):
        """Returns a specific subfield."""
        field = self.get_field(tag, address[0] if address else 0)
        return field.get_subfield(code, address[1] if address and len(address) > 1 else 0) if field else None

    def get_subfields(self, tag, *codes, **kwargs):
        """Returns subfields matching the codes."""
        field = self.get_field(tag, kwargs.get('place', 0))
        if not field or not isinstance(field, Datafield):
            return []
        return field.get_subfields(*codes) if codes else field.subfields

    def get_text(self, tag):
        """Returns concatenated text from all subfields of a field."""
        field = self.get_field(tag)
        if not field:
            return ''
        if isinstance(field, Controlfield):
            return field.value
        return ' '.join(sub.value for sub in field.subfields if sub.value)

    def set(self, tag, code, new_val, *, ind1=None, ind2=None, auth_control=True, address=[]):
        """Sets a field or subfield value."""
        place = address[0] if address else 0
        
        if tag[0:2] == '00':
            if place == 0 or not self.get_field(tag):
                field = Controlfield(tag, new_val, self.record_type)
                if place == 0 and self.get_field(tag):
                    self.fields[self.fields.index(self.get_field(tag))] = field
                else:
                    self.fields.append(field)
        else:
            field = self.get_field(tag, place)
            if not field:
                field = Datafield(tag, record_type=self.record_type)
                self.fields.append(field)
            field.set(code, new_val, ind1=ind1, ind2=ind2, place=address[1] if len(address) > 1 else 0, auth_control=auth_control)
        
        return self

    def set_values(self, *tuples):
        """Sets multiple values at once from tuples of (tag, code, value)."""
        for t in tuples:
            self.set(*t)
        return self

    def set_008(self):
        """Sets the 008 field based on other fields."""
        # Implementation depends on specific MARC format requirements
        pass

    def delete_field(self, tag_or_field, place=0):
        """Deletes a field by tag or field object."""
        if isinstance(tag_or_field, str):
            fields = self.get_fields(tag_or_field)
            if place < len(fields):
                self.fields.remove(fields[place])
        elif tag_or_field in self.fields:
            self.fields.remove(tag_or_field)
        return self

    def delete_fields(self, *tags):
        """Deletes all fields matching the tags."""
        for tag in tags:
            for field in self.get_fields(tag):
                self.fields.remove(field)
        return self

    def validate(self):
        """Validates the record structure."""
        # Implementation depends on validation rules
        return True

    @Decorators.check_connected
    def commit(self, user='admin', auth_check=True, update_attached=True):
        """Commits the record to the database."""
        if not self.id:
            self.id = self._increment_ids()
        
        doc = self.to_bson()
        doc['_modified'] = datetime.now()
        doc['_modifier'] = user
        
        result = self.handle().replace_one(
            {'_id': self.id},
            doc,
            upsert=True
        )
        
        if update_attached and auth_check:
            self.update_attached()
            
        return result

    def delete(self, user='admin'):
        """Deletes the record from the database."""
        if not self.id:
            return
        return self.handle().delete_one({'_id': self.id})

    def history(self):
        """Returns the record's history."""
        if not self.id:
            return []
        return list(DB.handle()[f'{self.record_type}_history'].find({'record_id': self.id}))

    def logical_fields(self, *names):
        """Returns a dict of the record's logical fields."""
        # Implementation depends on logical field definitions
        return {}

    def zmerge(self, to_merge):
        """Merges another record into this one."""
        # Implementation depends on merge strategy
        return self

    def xmerge(self, to_merge, overwrite=False):
        """Imports fields from another record."""
        for field in to_merge.fields:
            if overwrite or not self.get_field(field.tag):
                self.fields.append(copy.deepcopy(field))
        return self

    def diff(self, other):
        """Compares this record with another."""
        return Diff(self, other)

    def is_diff(self, other):
        """Returns True if the records are different."""
        return self.diff(other).different

    def to_bson(self):
        """Converts the record to BSON format."""
        doc = SON()
        doc['_id'] = self.id
        
        for field in self.fields:
            if isinstance(field, Controlfield):
                doc[field.tag] = field.value
            else:
                doc[field.tag] = field.to_bson()
                
        return doc

    def to_dict(self):
        """Converts the record to a dict."""
        doc = {'_id': self.id}
        
        for field in self.fields:
            if isinstance(field, Controlfield):
                doc[field.tag] = field.value
            else:
                doc[field.tag] = field.to_dict()
                
        return doc

    def to_json(self, to_indent=None):
        """Converts the record to JSON."""
        return json.dumps(self.to_dict(), indent=to_indent)

    def to_mij(self):
        """Converts the record to MARC-in-JSON format."""
        mij = {}
        
        for field in self.fields:
            if isinstance(field, Controlfield):
                mij[field.tag] = field.value
            else:
                mij[field.tag] = field.to_mij()
                
        return mij

    def to_mrc(self, *tags, language=None, write_id=True):
        """Converts the record to MARC21 binary format."""
        leader = '     '  # Placeholder leader
        fields = []
        
        if write_id and self.id:
            fields.append(Controlfield('001', str(self.id)))
            
        for field in self.get_fields(*tags) if tags else self.fields:
            if field.tag != '001' or not write_id:
                fields.append(field)
                
        # Calculate directory and base address
        directory = ''
        base_address = len(leader) + (len(fields) * 12) + 1
        field_data = []
        
        for field in fields:
            if isinstance(field, Controlfield):
                data = field.to_mrc()
            else:
                data = field.to_mrc(language=language)
                
            entry = f'{field.tag:03}{base_address:04}{len(data):04}'
            directory += entry
            field_data.append(data)
            base_address += len(data)
            
        record = leader + directory + '\x1e' + ''.join(field_data) + '\x1d'
        length = len(record)
        
        # Update leader with correct length
        record = f'{length:05}' + record[5:]
        
        return record.encode('utf-8')

    def to_mrk(self, *tags, language=None, write_id=True):
        """Converts the record to MARC21 text format."""
        lines = []
        
        if write_id and self.id:
            lines.append(f'=001  {self.id}')
            
        for field in self.get_fields(*tags) if tags else self.fields:
            if field.tag != '001' or not write_id:
                lines.append(field.to_mrk(language=language))
                
        return '\n'.join(lines)

    def to_str(self, *tags, language=None):
        """Returns a human-readable string representation."""
        return self.to_mrk(*tags, language=language)

    def to_xml_raw(self, *tags, language=None, xref_prefix='', write_id=True):
        """Converts the record to XML ElementTree Element."""
        record = ElementTree.Element('record')
        
        if write_id and self.id:
            controlfield = ElementTree.SubElement(record, 'controlfield', {'tag': '001'})
            controlfield.text = str(self.id)
            
        for field in self.get_fields(*tags) if tags else self.fields:
            if field.tag != '001' or not write_id:
                if isinstance(field, Controlfield):
                    controlfield = ElementTree.SubElement(record, 'controlfield', {'tag': field.tag})
                    controlfield.text = field.value
                else:
                    datafield = ElementTree.SubElement(record, 'datafield', {
                        'tag': field.tag,
                        'ind1': field.ind1,
                        'ind2': field.ind2
                    })
                    
                    for subfield in field.subfields:
                        attrib = {'code': subfield.code}
                        if hasattr(subfield, 'xref'):
                            attrib['xref'] = xref_prefix + str(subfield.xref)
                        ElementTree.SubElement(datafield, 'subfield', attrib).text = subfield.value
                        
        return record

    def to_xml(self, *tags, language=None, xref_prefix='', write_id=True):
        """Converts the record to XML string."""
        return ElementTree.tostring(
            self.to_xml_raw(*tags, language=language, xref_prefix=xref_prefix, write_id=write_id),
            encoding='utf-8'
        ).decode('utf-8')

    def to_jmarcnx(self):
        """Converts the record to JMARCnx format."""
        # Similar to MARC-in-JSON but with some differences
        pass

    def from_mij(self, string):
        """Parses a MARC-in-JSON string."""
        doc = json.loads(string)
        self.parse(doc)
        return self

    @classmethod
    def from_mrc(cls, string):
        """Parses a MARC21 binary string."""
        # Implementation would parse MARC binary format
        pass

    @classmethod
    def from_mrk(cls, string, auth_control=True):
        """Parses a MARC21 text string."""
        # Implementation would parse MARC text format
        pass

    @classmethod
    def from_xml_raw(cls, root, *, auth_control=False):
        """Parses an XML ElementTree Element."""
        doc = {'_id': None}
        
        for elem in root:
            tag = elem.attrib['tag']
            
            if elem.tag == 'controlfield':
                doc[tag] = elem.text
            else:
                field = {
                    'indicators': [elem.attrib.get('ind1', ' '), elem.attrib.get('ind2', ' ')],
                    'subfields': []
                }
                
                for sub in elem:
                    subfield = {'code': sub.attrib['code']}
                    if 'xref' in sub.attrib:
                        subfield['xref'] = sub.attrib['xref']
                    else:
                        subfield['value'] = sub.text
                    field['subfields'].append(subfield)
                    
                doc[tag] = field
                
        return cls(doc, auth_control=auth_control)

    @classmethod
    def from_xml(cls, string):
        """Parses an XML string."""
        return cls.from_xml_raw(ElementTree.fromstring(string))

    @classmethod
    def from_json(cls, string, auth_control=False):
        """Parses a JSON string."""
        return cls(json.loads(string), auth_control=auth_control)

class Bib(Marc):
    record_type = 'bib'
    set_class = BibSet

    def __init__(self, doc={}, **kwargs):
        self.record_type = 'bib'
        super().__init__(doc, **kwargs)

    #### shorctuts

    def symbol(self):
        return self.get_value('191', 'a')

    def symbols(self):
        return self.get_values('191', 'a')

    def title(self):
        return ' '.join(self.get_values('245', 'a', 'b', 'c'))

    def date(self):
        return self.get_value('269', 'a')

    #### files

    def files(self, *langs):
        if langs:
            langs = [langs]
        else:
            langs = ['AR', 'ZH', 'EN', 'FR', 'ES', 'RU', 'DE']

        symbol = self.symbol()
        
        files = [File.latest_by_identifier_language(Identifier('symbol', symbol), lang) for lang in langs]

        return [f.uri for f in filter(None, files)]

    def file(self, lang):
        symbol = self.symbol()

        return File.latest_by_identifier_language(Identifier('symbol', symbol), lang).uri

class Auth(Marc):
    record_type = 'auth'
    set_class= AuthSet
    _cache = {}
    _xcache = {}
    _pcache = {}
    _langcache = {}
    _acache = {}

    @classmethod
    def build_cache(cls):
        '''Stores all auth headings to the the lookup cache for use in long
        batch operations'''

        total, chars = DB.auths.estimated_document_count(), 0

        for i, auth in enumerate(AuthSet.from_query({})):
            j = i + 1

            for subfield in auth.heading_field.subfields:
                if auth.id in Auth._cache:
                    Auth._cache[auth.id][subfield.code] = subfield.value
                else:
                    Auth._cache[auth.id] = {subfield.code: subfield.value}

            if j % 1000 == 0 or j == total:
                status = f'Building auth cache: {j} / {total}'
                print(('\b' * chars) + status, end='', flush=True)
                chars = len(status)

        print('\n')

    @classmethod
    def lookup(cls, xref, code, language=None):
        '''Returns the authotiry controlled value for an xref and subfield code'''

        if language:
            cached = Auth._langcache.get(xref, {}).get(code, {}).get(language, None)
        else:
            cached = Auth._cache.get(xref, {}).get(code, None)
            
        if cached:
            return cached
            
        label_tags = Config.auth_heading_tags()
        label_tags += Config.auth_language_tags() if language else []
        auth = Auth.from_query({'_id': xref}, projection=dict.fromkeys(label_tags, 1))
        value = auth.heading_value(code, language) if auth else None

        if language:
            Auth._langcache[xref] = {code: {language: value}}
        else:
            if xref in Auth._cache:
                Auth._cache[xref][code] = value
            else:
                Auth._cache[xref] = {code: value}

        return value

    @classmethod
    def xlookup(cls, tag, code, value, *, record_type):
        '''Returns all the xrefs that match a given value in the given tag and subfield code'''

        auth_tag = Config.authority_source_tag(record_type, tag, code)

        if auth_tag is None:
            return

        if cached := Auth._xcache.get(value, {}).get(auth_tag, {}).get(code, None):
            return cached

        query = Query(Condition(auth_tag, {code: value}, record_type='auth'))
        auths = AuthSet.from_query(query.compile(), projection={'_id': 1})
        xrefs = [r.id for r in list(auths)]

        Auth._xcache.setdefault(value, {}).setdefault(auth_tag, {})[code] = xrefs

        return xrefs

    @classmethod
    def xlookup_multi(cls, tag, subfields, *, record_type):
        '''Lookup by multiple subfields'''
        
        # pairs of code and value {'a': 'val1', 'b': 'val2'}
        assert [isinstance(x, Subfield) for x in subfields]
        auth_tag = Config.authority_source_tag(record_type, tag, subfields[0].code) # assume same source tag

        if auth_tag is None:
            return

        values = ''.join([x.value for x in subfields])
        cached = Auth._xcache.get('__multi__', {}).get(values, {}).get(auth_tag, {})
        
        if cached:
            return cached

        query = Query(Condition(auth_tag, dict(zip([x.code for x in subfields], [x.value for x in subfields])), record_type='auth'))
        auths = AuthSet.from_query(query.compile(), projection={'_id': 1})
        xrefs = [r.id for r in list(auths)]
        Auth._xcache.setdefault('__multi__', {}).setdefault(values, {})[auth_tag] = xrefs

        return xrefs

    @classmethod
    def resolve_ambiguous(cls, *, tag: str, subfields: list, record_type: str) -> int:
        '''Determines if there is an exact authority match for specific subfields'''

        subfields_str = str([(x.code, x.value) for x in subfields])

        if xref := Auth._acache.get(subfields_str):
            return xref

        if matches := cls.xlookup_multi(tag, subfields, record_type=record_type):
            if len(matches) == 1:
                Auth._acache.setdefault(subfields_str, matches[0])

                return matches[0]
            elif len(matches) > 1:
                exact_matches = []

                for xref in matches:
                    auth_subfields = cls.from_id(xref).heading_field.subfields
                    auth_subfields = [(x.code, x.value) for x in auth_subfields]

                    if [(x.code, x.value) for x in subfields] ==  auth_subfields:
                        exact_matches.append(xref)

                    if exact_matches:
                        Auth._acache.setdefault(subfields_str, exact_matches[0])

                        return exact_matches[0]
                
        return None

    @classmethod
    def partial_lookup(cls, tag, code, string, *, record_type, limit=25):
        """Returns a list of tuples containing the authority-controlled values
        that match the given string

        Positional arguments
        --------------------
        tag : str
        code : str
        string : str
            The string to match against

        Keyword arguments
        -----------------
        record_type : 'bib' or 'auth'
        limit : int
            Limits the results. Default is 25

        Returns
        -------
        List(Tuple)
            A list of pairs, the first element in the pair is the string value
            and the second is the xref#
        """

        cached = Auth._pcache.get(tag, {}).get(code, {}).get(string, None)

        if cached:
            return cached

        auth_tag = Config.authority_source_tag(record_type, tag, code)

        if auth_tag is None:
            return

        query = Query(Condition(auth_tag, {code: Regex(string, 'i')}))
        auths = AuthSet.from_query(
            query.compile(),
            #collation=Collation(locale='en', strength=2),
            projection=dict.fromkeys(Config.auth_heading_tags(), 1),
            limit=limit
        )
        results = list(auths)
        
        Auth._pcache.setdefault(tag, {}).setdefault(code, {}).update({string: results})

        return results

    def __init__(self, doc={}, **kwargs):
        self.record_type = 'auth'
        self._heading_field = None
        super().__init__(doc, **kwargs)

    @property    
    def heading_field(self):
        """Returns the heading field of the authority record.
        
        Returns
        -------
        dlx.marc.Datafield
        """
        
        if self._heading_field:
            return self._heading_field
            
        self._heading_field = next(filter(lambda field: field.tag[0:1] == '1', self.fields), None)
        
        return self._heading_field

    def heading_value(self, code, language=None):
        """Returns the value of the specified subfield of the heading field of 
        the authority record.
        
        Parameters
        ----------
        code : str
            The code of the subfield of the heading field to get.
        
        Returns
        -------
        str
        """
        
        if language:
            tag = self.heading_field.tag
            lang_tag = Config.language_source_tag(tag, language)
            source_field = self.get_field(lang_tag)

            if source_field is None:
                return '**Linked Auth Translation Not Found**'
        else:
            source_field = self.heading_field

            if source_field is None:
                return '**Linked Auth Label Not Found**'

        for sub in filter(lambda sub: sub.code == code, source_field.subfields):
            return sub.value

    def in_use(self, *, usage_type=None):
        """Returns the count of records using the authority.
        
        Parameters
        ---------
        usage_type : ("bib"|"auth"), None
            If None, counts total use in both
        
        Returns
        -------
        int
        """
        
        if not self.id:
            return
        
        def count(lookup_class, xref):
            tags = list(Config.bib_authority_controlled.keys()) if lookup_class == Bib else list(Config.auth_authority_controlled.keys())
            set_class = BibSet if lookup_class == Bib else AuthSet

            return set_class.from_query({'$or': [{f'{tag}.subfields.xref': xref} for tag in tags]}).count

        if usage_type is None:
            total = 0
            
            for cls in (Bib, Auth):
                total += count(cls, self.id)
                
            return total
        if usage_type == 'bib':
            return count(Bib, self.id)
        elif usage_type == 'auth':
            return count(Auth, self.id)          
        else:    
            raise Exception('Invalid usage_type')

    def list_attached(self, usage_type=None):
        """List the records attached to this auth record"""

        def list_records(lookup_class, xref):
            tags = list(Config.bib_authority_controlled.keys()) if lookup_class == BibSet else list(Config.auth_authority_controlled.keys())
            return [record for tag in tags for record in lookup_class.from_query({f'{tag}.subfields.xref': xref})]

        if usage_type == 'bib':
            return list_records(BibSet, self.id)
        elif usage_type == 'auth':
            return list_records(AuthSet, self.id)
        elif usage_type is None:
            return [record for cls in (BibSet, AuthSet) for record in list_records(cls, self.id)]
        else:
            raise Exception('Invalid "usage_type"')

    def merge(self, *, user, losing_record):
        if not isinstance(losing_record, Auth):
            raise Exception("Losing record must be of type Auth")

        # for debugging
        DB.handle['merge_log'].insert_one({'record_type': 'auth', 'record_id': losing_record.id, 'action': 'losing', 'time': datetime.now()})
        DB.handle['merge_log'].insert_one({'record_type': 'auth', 'record_id': self.id, 'action': 'gaining', 'time': datetime.now()})

        def update_records(record_type, gaining, losing):
            authmap = getattr(Config, f'{record_type}_authority_controlled')
            
            # build query for all records that are linked to the losing auth
            conditions = []
                 
            for ref_tag, d in authmap.items():
                for subfield_code, auth_tag in d.items():
                    if auth_tag == losing.heading_field.tag:
                        conditions.append(Raw({f'{ref_tag}.subfields.xref': losing.id}, record_type=record_type))

            if len(conditions) == 0:
                return 0
            
            cls = BibSet if record_type == 'bib' else AuthSet
            query = Query(Or(*conditions))
            
            #  update the records linked to the losing auth with the gaining auth id
            changed = 0

            for record in cls.from_query(query):
                state = record.to_bson()
                
                for i, field in enumerate(record.fields):
                    if isinstance(field, Datafield):
                        for subfield in field.subfields:
                            if hasattr(subfield, 'xref') and subfield.xref == losing.id:
                                subfield.xref = gaining.id
                        
                                if field in record.fields[0:i] + record.fields[i+1:]:
                                    del record.fields[i] # duplicate field

                if record.to_bson() != state:
                    # the record has actually changed

                    def do_commit():
                        # we can skip the auth validation because these records should already be validated
                        # Wrapping this in a try/except block and sending the exception to a configured log
                        # surfaces exceptions that occur in a thread. This is the only threaded function.
                        try:
                            record.commit(user=user, auth_check=False)
                        except Exception as err:
                            LOGGER.exception(err)

                        # for debugging
                        DB.handle['merge_log'].insert_one({'record_type': record_type, 'record_id': record.id, 'action': 'updated', 'time': datetime.now()})

                    t = threading.Thread(target=do_commit, args=[])
                    t.setDaemon(False) # stop the thread after complete
                    t.start()
                
                changed += 1

            return changed
        
        changed = 0
        
        for record_type in ('bib', 'auth'):
            changed += update_records(record_type, self, losing_record)    
        
        i = 0

        while losing_record.in_use(usage_type='bib') or losing_record.in_use(usage_type='auth'):
            # wait for all the links to be updated, otherwise the delete fails
            i += 1

            if i > 1200:
                raise Exception("The merge is taking too long (> 1200 seconds)")

            time.sleep(1)

        losing_record.delete(user)

        # add to history
        DB.handle['auth_history'].update_one({'_id': losing_record.id}, {'$set': {'merged': {'into': self.id, 'time': datetime.now()}}})

        # for debugging
        DB.handle['merge_log'].insert_one({'record_type': 'auth', 'record_id': losing_record.id, 'action': 'deleted', 'time': datetime.now()})
        DB.handle['merge_log'].insert_one({'record_type': 'auth', 'record_id': self.id, 'action': 'merge complete', 'time': datetime.now()})

class Diff():
    """Compare two Marc objects.

    Atrributes
    ----------
    records : list(dlx.marc.Marc)
        List of the two records being compared
    different : bool
        True if the records are different, else False
    same :
        True if the records are the same, else False
    a : list(dlx.marc.Field)
        The fields unique to record "a"
    b : list(dlx.marc.Field)
        The fields unique to record "b"
    c : list(dlx.marc.Field)
        The fields common to both records
    d : list(dlx.marc.Field)
        Fields that are common to both records but in a different order
    e : list(dlx.marc.Field)
        Fields that are duplicated in both records a different number of times
    """

    def __init__(self, a: Marc, b: Marc):
        assert all([isinstance(x, Marc) for x in (a, b)])
        self.records = (a, b)

        # fields unique to record a
        self.a = list(filter(lambda x: x not in b.fields, a.fields))
        
        # fields unique to record b
        self.b = list(filter(lambda x: x not in a.fields, b.fields))
        
        # fields common to both records
        self.c = list(filter(lambda x: x in b.fields, a.fields))
        
        # field orders are different
        self.d = [x for x in self.c if self.records[0].get_fields(x.tag).index(x) != self.records[1].get_fields(x.tag).index(x)]

        # fields that are duplicated a different number of times 
        a_fields = Counter([x.to_mrk() for x in a.fields])
        b_fields = Counter([x.to_mrk() for x in b.fields])

        self.e = [field for field in self.c if a_fields[field.to_mrk()] != b_fields[field.to_mrk()]]

        # boolean record equality check
        self.different = True if self.a or self.b or self.d or self.e else False
        self.same = not self.different

### Field classes

class Field():
    def __init__(self):
        raise Exception('Cannot instantiate fom base class')

    def to_bson(self):
        raise Exception('This is a stub')

class Controlfield(Field):
    def __eq__(self, other):
        if not isinstance(other, Controlfield):
            return False
        
        if self.tag != other.tag:
            return False

        return self.value == other.value

    def __init__(self, tag, value, record_type=None):
        self.record_type = record_type
        self.tag = tag
        self.value = value

    def set(self, value):
        self.value = value

    def to_mij(self):
        return {self.tag: self.value}

    def to_mrc(self, term=u'\u001e', language=None):
        return self.value + term

    def to_mrk(self, language=None):
        return '={}  {}'.format(self.tag, self.value)

class Datafield(Field):
    def __eq__(self, other):
        if not isinstance(other, Datafield):
            return False

        if self.tag != other.tag:
            return False
        
        return self.to_dict() == other.to_dict()

    @classmethod
    def from_dict(cls, *, record_type, tag, data, auth_control=False):
        self = cls()
        self.record_type = record_type
        self.tag = tag

        self.ind1 = data['indicators'][0]
        self.ind2 = data['indicators'][1]

        assert len(data['subfields']) > 0
        
        for sub in data['subfields']:
            if 'xref' in sub:
                if auth_control:
                    self.set(sub['code'], int(sub['xref']), place='+')
                else:
                    self.subfields.append(Linked(sub['code'], sub['xref']))
            elif 'value' in sub:
                if auth_control:
                    self.set(sub['code'], str(sub['value']), place='+')
                else:
                    self.subfields.append(Literal(sub['code'], sub['value']))
            else:
                raise ValueError

        return self

    @classmethod
    def from_json(cls, *args, **kwargs):
        kwargs['data'] = json.loads(kwargs['data'])

        return cls.from_dict(*args, **kwargs)

    @classmethod
    def from_jmarcnx(cls, *args, **kwargs):
        return cls.from_json(*args, **kwargs)

    def __init__(self, tag=None, ind1=None, ind2=None, subfields=None, record_type=None):
        self.record_type = record_type
        self.tag = tag
        self.ind1 = ind1 or ' '
        self.ind2 = ind2 or ' '
        self.subfields = subfields or []

    @property
    def indicators(self):
        return [self.ind1, self.ind2]

    def get_value(self, code, *, place=0):
        sub = self.get_subfield(code, place=place)

        return sub.value if sub else ''

    def get_values(self, *codes):
        values = []

        for code in codes:
            i = 0

            while self.get_value(code, place=i):
                values.append(self.get_value(code, place=i))
                i += 1

        return values

    def get_xrefs(self):
        return list(set([sub.xref for sub in filter(lambda x: hasattr(x, 'xref'), self.subfields)]))

    def get_xref(self, code):
        return next((sub.xref for sub in filter(lambda x: hasattr(x, 'xref') and x.code == code, self.subfields)), None)

    def get_subfields(self, code):
        return filter(lambda x: x.code == code, self.subfields)

    def get_subfield(self, code, place=None):
        if place is None or place == 0:
            return next(self.get_subfields(code), None)

        for i, sub in enumerate(self.get_subfields(code)):
            if i == place:
                return sub

    def set(self, code, new_val, *, ind1=None, ind2=None, place=0, auth_control=True):
        if not new_val and not ind1 and not ind2:
            return self
            
        if auth_control and not self.record_type:
            raise Exception('Datafield attribute "record_type" must be set to determine authority control')

        if auth_control == True and Config.is_authority_controlled(self.record_type, self.tag, code):
            if isinstance(new_val, int):
                xref = new_val

                if not Auth.lookup(xref, code): 
                    raise InvalidAuthXref(self.record_type, self.tag, code, new_val)

            else:
                xrefs = Auth.xlookup(self.tag, code, new_val, record_type=self.record_type)

                if len(xrefs) == 0:
                    raise InvalidAuthValue(self.record_type, self.tag, code, new_val)
                elif len(xrefs) > 1:
                    raise AmbiguousAuthValue(self.record_type, self.tag, code, new_val)

                new_val = xrefs[0]
        else:
            auth_control = False

        if new_val:
            # existing subfield
            # walk to the tree to replace the subfield object
            i, j = 0, 0
            
            for i, sub in enumerate(self.subfields):
                
                if sub.code == code:
                    if j == place:
                        self.subfields[i] = Linked(code, new_val) if auth_control else Literal(code, new_val)
            
                        return self
                    
                    j += 1

            # new subfield
            if place in ('+', 0):
                self.subfields.append(Linked(code, new_val) if auth_control else Literal(code, new_val))
            elif place > j or not isinstance(place, int):
                raise Exception(f'Invalid subfield place {place}')

        if ind1: self.ind1 = ind1
        if ind2: self.ind2 = ind2

        return self

    def to_bson(self):
        b = SON()
        b['indicators'] = self.ind1, self.ind2,
        b['subfields'] = [sub.to_bson() for sub in self.subfields]

        return b

    def to_dict(self):
        d = {}        
        d['indicators'] = [self.ind1, self.ind2]
        d['subfields'] = [sub.to_dict() for sub in filter(lambda x: x.value, self.subfields)]

        return d

    def to_json(self, to_indent=None):
        return json.dumps(self.to_dict(), indent=to_indent)

    def to_mij(self):
        mij = {self.tag: {}}

        mij[self.tag]['ind1'] = self.ind1
        mij[self.tag]['ind2'] = self.ind2

        subs = []

        for sub in self.subfields:
            subs.append({sub.code : sub.value})

        mij[self.tag]['subfields'] = subs

        return mij

    def to_mrc(self, delim=u'\u001f', term=u'\u001e', language=None):
        string = self.ind1 + self.ind2

        for sub in self.subfields:
            if language and Config.linked_language_source_tag(self.record_type, self.tag, sub.code, language):
                value = sub.translated(language)
            else: 
                value = sub.value or ''

            string += ''.join([delim + sub.code + value])

        return string + term

    def to_mrk(self, language=None):
        field = copy.deepcopy(self) # so as not to alter the original object's data
        inds = field.ind1 + field.ind2
        inds = inds.replace(' ', '\\')
        inds = inds.replace('_', '\\')

        # add first xref found to $0 if $0 doesn't already exist
        if subfield := next(filter(lambda x: hasattr(x, 'xref'), field.subfields), None):
            if field.get_subfield('0') is None:
                field.subfields.append(Literal('0', str(subfield.xref)))

        string = f'={field.tag}  {inds}'

        for sub in field.subfields:
            if language and Config.linked_language_source_tag(self.record_type, field.tag, sub.code, language):
                value = sub.translated(language)
            else: 
                value = sub.value

            string += f'${sub.code}{value}'

        return string

### Subfield classes

class Subfield():
    def __init__(self):
        raise Exception('Cannot instantiate fom base class')

    def to_bson(self):
        raise Exception('This is a stub')

    @classmethod
    def is_linked(cls):
        if cls.__name__ == 'Linked':
            return True
        else:
            return False

class Literal(Subfield):
    def __init__(self, code, value):
        self.code = code
        self.value = value

    def to_bson(self):
        b = SON()
        b['code'], b['value'] = self.code, self.value

        return b

    def to_dict(self):
        return {'code': self.code, 'value': self.value}

class Linked(Subfield):
    def __init__(self, code, xref):
        self.code = code
        self.xref = int(xref)
        self._value = None

    @property
    def value(self):
        value = Auth.lookup(self.xref, self.code)
        
        if not value:
            warn(f'Linked authority {self.xref} not found')
            
        return value

    def translated(self, language):
        return Auth.lookup(self.xref, self.code, language)

    def to_bson(self):
        b = SON()
        b['code'], b['xref'] = self.code, self.xref

        return b

    def to_dict(self):
        return {'code': self.code, 'value': self.value, 'xref': self.xref}

### Matcher classes
# deprecated

class Matcher(Condition):
    # for backwards compatibility

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        warn('dlx.marc.Matcher is deprecated. Use dlx.marc.Condition instead')

class OrMatch(Or):
    # for backwards compatibility

    def __init__(self, *matchers):
        super().__init__(*matchers)
        self.matchers = matchers

        warn('dlx.marc.OrMatch is deprecated. Use dlx.marc.query.Or instead')

# end
