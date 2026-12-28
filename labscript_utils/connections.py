#####################################################################
#                                                                   #
# /connections.py                                                   #
#                                                                   #
# Copyright 2013, Monash University                                 #
#                                                                   #
# This file is part of labscript_utils, in the labscript suite      #
# (see http://labscriptsuite.org), and is licensed under the        #
# Simplified BSD License. See the license.txt file in the root of   #
# the project for the full license.                                 #
#                                                                   #
#####################################################################

import contextlib

import labscript_utils.h5_lock, h5py
import labscript_utils.properties
import logging
import numpy as np
import copy
import sys
from zprocess import raise_exception_in_thread
from labscript_utils import ensure_str
from labscript_profile.legacy_files import warn_legacy_file


class ConnectionTable:
    """The connection table stored in an HDF5 file.

    Parameters
    ----------
    h5file : str or h5py.File
        The file's path, or the open file, which is left open.
    logging_prefix : str, optional
        If given, log to the logger ``<logging_prefix>.ConnectionTable``.
    exceptions_in_thread : bool, optional
        If True, a failure to read or parse the table is raised in a new
        thread with `zprocess.raise_exception_in_thread` instead of being
        raised from the constructor.

    Attributes
    ----------
    filepath : str
        The file the table was read from.
    raw_table : numpy.ndarray
        The connection table dataset as read, empty if the file has none.
    table : dict
        `Connection` objects keyed by device name.
    toplevel_children : dict
        The `Connection` objects with no parent port, keyed by device name.
    master_pseudoclock : str or None
        Name of the master pseudoclock, if the file records one.
    """

    def __init__(self, h5file, logging_prefix=None, exceptions_in_thread=False):
        is_open = isinstance(h5file, h5py.File)
        self.filepath = h5file.filename if is_open else h5file
        self.logger = None
        if logging_prefix is not None:
            self.logger = logging.getLogger(f'{logging_prefix}.ConnectionTable')
            self.logger.debug('Parsing connection table from %s', self.filepath)

        self.toplevel_children = {}
        self.table = {}
        self.master_pseudoclock = None
        self.raw_table = np.empty(0)

        try:
            if is_open:
                file_context = contextlib.nullcontext(h5file)
            else:
                file_context = h5py.File(h5file, 'r')
            with file_context as hdf5_file:
                try:
                    dataset = hdf5_file['connection table']
                except Exception:
                    if self.logger:
                        self.logger.error(
                            'could not open connection table dataset in %s',
                            self.filepath,
                        )
                    if exceptions_in_thread:
                        raise_exception_in_thread(sys.exc_info())
                    else:
                        raise
                    return

                self.raw_table = dataset[:]
                try:
                    self.master_pseudoclock = ensure_str(dataset.attrs['master_pseudoclock'])
                except KeyError:
                    pass

                try:
                    all_connections = [
                        Connection(raw_row, self.filepath) for raw_row in self.raw_table
                    ]
                    self.table = {connection.name: connection for connection in all_connections}
                    for name, connection in self.table.items():
                        connection._populate_relatives(self.table)
                        if connection.parent_port is None:
                            self.toplevel_children[name] = connection
                except Exception:
                    if self.logger:
                        self.logger.error(
                            'Could not parse connection table in %s', self.filepath
                        )
                    if exceptions_in_thread:
                        raise_exception_in_thread(sys.exc_info())
                    else:
                        raise

        except Exception:
            if self.logger:
                self.logger.exception(
                    'Could not open connection table file %s', self.filepath
                )
            if exceptions_in_thread:
                raise_exception_in_thread(sys.exc_info())
            else:
                raise

    def compare_to(self, other):
        """Check that this table contains every device in another table.

        Devices that exist only in this table are ignored, and each device is
        compared as in `Connection.compare_to`.

        Returns
        -------
        tuple of (bool, dict)
            Whether the tables are compatible, and a dict describing the
            differences, empty when they are. Its keys are
            ``'children_missing'`` (devices of `other` absent here, name to
            True), ``'children'`` (name to the error dict from
            `Connection.compare_to`) and, if `other` is not a
            `ConnectionTable`, ``'error'``.
        """
        if not isinstance(other, ConnectionTable):
            return False, {"error": "The connection table passed in is not a valid connection table"}
        error = {}
        # Check if top level children in other table are a subset of self.
        for name, connection in other.toplevel_children.items():
            if not name in self.toplevel_children:
                if self.logger: self.logger.error('missing: %s ', name)
                if "children_missing" not in error:
                    error["children_missing"] = {}
                error["children_missing"][name] = True
            else:
                # for each top level child in other, check if children of that object are also children of the child in self.
                result, child_error = self.toplevel_children[name].compare_to(connection)
                if not result:
                    if self.logger: self.logger.error('Connection table mismatch')
                    if "children" not in error:
                        error["children"] = {}
                    error["children"][name] = child_error

        if error != {}:
            return False,error
        else:
            return True,error

    def print_details(self):
        """Print the device tree, children indented below their parent."""
        for key, value in self.toplevel_children.items():
            print(key)
            value.print_details('  ')

    def get_attached_devices(self):
        """Find the devices connected to BLACS, as a dict of name to class name."""
        attached_devices = {}
        for name, device in self.table.items():
            if device.BLACS_connection:
                # The device is connected to BLACS. Save its name and class:
                attached_devices[name] = device.device_class
        return attached_devices

    def find_child(self, parent_name, parent_port):
        """Find the device connected to a given port of a given device, or None."""
        if isinstance(parent_name, bytes):
            parent_name = parent_name.decode()
        if isinstance(parent_port, bytes):
            parent_port = parent_port.decode()
        for name, connection in self.table.items():
            if (connection.parent_name == parent_name
                    and connection.parent_port == parent_port):
                return connection
        return None

    def find_by_name(self,name):
        """Find a device by name, searching the whole device tree, or None."""
        name = ensure_str(name)
        for device_name, connection in self.toplevel_children.items():
            if device_name == name:
                return connection
            else:
                result = connection.find_by_name(name)
                if result is not None:
                    return result
        return None

    def remove_device(self, device_name):
        """Remove a device from the table, but keep it in `raw_table`.

        This lets comparisons of connection tables fail for tables with broken
        devices.
        """
        if device_name in self.toplevel_children:
            del self.toplevel_children[device_name]
        if device_name == self.master_pseudoclock:
            self.master_pseudoclock = None
        connection = self.table.pop(device_name)
        if connection.parent is not None:
            connection.parent.child_list.pop(device_name, None)


class Connection:
    """A row of the connection table.

    The row's fields are deserialised and presented as attributes, with
    defaults supplied for fields that older HDF5 files lack.

    Attributes
    ----------
    name, device_class, parent_name, parent_port, unit_conversion_class,
    BLACS_connection : str or None
        The row's 'name', 'class', 'parent', 'parent port', 'unit conversion
        class' and 'BLACS_connection' fields. `parent_port` and
        `unit_conversion_class` are None if the row has none.
    unit_conversion_params, properties : dict
        Copies of the row's 'unit conversion params' and 'properties' fields.
    child_list : dict
        The `Connection` objects of child devices, keyed by name. Filled in
        by the `ConnectionTable`.
    parent : Connection or None
        The parent device. Filled in by the `ConnectionTable`.
    filepath : str or None
        The file the row was read from, the ``filepath`` argument, named in the
        warning that a row is in a legacy form.
    """
    _defaults = {'unit conversion class': None,
                'unit conversion params': {},
                'BLACS_connection': "",
                'properties': {}}

    def __init__(self, raw_row, filepath=None):
        self.filepath = filepath
        # The name a warning about a legacy row gives the file:
        self._source = filepath or 'A connection table'

        # Populate a dict with the defaults:
        self._rowdict = self._defaults.copy()

        # Put the given values in, overwriting the defaults if applicable:
        deserialised_items = {ensure_str(name): self._deserialise(name, value)
                              for name, value in zip(raw_row.dtype.names, raw_row)}
        # LEGACY CONNECTION TABLE COMPATIBILITY. DEPRECATED CODE, WILL BE REMOVED.
        missing = [name for name in self._defaults if name not in deserialised_items]
        if missing:
            warn_legacy_file(
                self._source, f'has a connection table without the columns {missing}'
            )

        self._rowdict.update(deserialised_items)

        # Populate attributes:
        self.name = self._rowdict['name']
        self.device_class = self._rowdict['class']
        self.parent_name = self._rowdict['parent']
        self.parent_port = self._rowdict['parent port']
        self.unit_conversion_class = self._rowdict['unit conversion class']
        # LEGACY BARE UNIT CONVERSION NAMES. DEPRECATED CODE, WILL BE REMOVED.
        if self.unit_conversion_class is not None and '.' not in self.unit_conversion_class:
            warn_legacy_file(
                self._source,
                f'names the unit conversion class {self.unit_conversion_class!r} '
                'without its module',
            )
        self._unit_conversion_params = self._rowdict['unit conversion params']
        self.BLACS_connection = self._rowdict['BLACS_connection']
        self._properties = self._rowdict['properties']

        # To be populated by self._populate_relatives:
        self.child_list = {}
        self.parent = None

    def _deserialise(self, name, value):
        if name in ['parent port', 'unit conversion class']:
            # If no unit conversion class, or parent port, set to the object
            # None, otherwise leave as the parent port string or unit
            # conversion class name as a (unicode) string
            if ensure_str(value) == 'None':
                return None
        elif name in ['unit conversion params', 'properties']:
            return labscript_utils.properties._deserialise_column(value, self._source)
        return ensure_str(value)

    def _populate_relatives(self, table):
        for name, connection in table.items():
            if connection.parent_name == self.name:
                self.child_list[connection.name] = connection
            if name == self.parent_name:
                self.parent = connection

    def __eq__(self, other):
        return self._rowdict == other._rowdict

    def __ne__(self, other):
        return self._rowdict != other._rowdict

    @property
    def unit_conversion_params(self):
        # Return a copy so calling code can't modify our instance attribute
        return copy.deepcopy(self._unit_conversion_params)

    @property
    def properties(self):
        # Return a copy so calling code can't modify our instance attribute
        return copy.deepcopy(self._properties)

    def compare_to(self, other_connection):
        """Check that another connection's device and its children exist here.

        Compares the name, class, parent port, unit conversion, BLACS
        connection and properties, then recurses into the children of
        `other_connection`. Children present only here are ignored.

        Returns
        -------
        tuple of (bool, dict)
            Whether the devices match, and a dict describing the differences,
            which is empty when they do. Its keys are the attribute names that
            differ (value True), ``'children_missing'`` (children of
            `other_connection` absent here, name to True) and ``'children'``
            (name to the error dict of that child).
        """
        if not isinstance(other_connection,Connection):
            return False,{"error":"Internal Error. Connection Table object is corrupted."}

        error = {}
        # Compare all parameters between this connection, and other connection
        if self.name != other_connection.name:
            error["name"] = True
        if self.device_class != other_connection.device_class:
            error["device_class"] = True
        if self.parent_port != other_connection.parent_port:
            error["parent_port"] = True
        if self.unit_conversion_class != other_connection.unit_conversion_class:
            error["unit_conversion_class"] = True
        if self.unit_conversion_params != other_connection.unit_conversion_params:
            error["unit_conversion_params"] = True
        if self.BLACS_connection != other_connection.BLACS_connection:
            error["BLACS_connection"] = True
        if self.properties != other_connection.properties:
            error["properties"] = True

        # for each child in other_connection, check that the child also exists here
        for name, connection in other_connection.child_list.items():
            if not name in self.child_list:
                error.setdefault("children_missing",{})
                error["children_missing"][name] = True

            else:
                # call compare_to on child so that we can check it's children!
                result, child_error = self.child_list[name].compare_to(connection)
                if not result:
                    error.setdefault("children",{})
                    error["children"][name] = child_error

        if error != {}:
            return False, error
        else:
            return True, error

    def print_details(self,indent):
        """Print the names of all descendants, each level indented further."""
        for name, child in self.child_list.items():
            print(indent + name)
            child.print_details(indent + '  ')

    def find_child(self, parent_name, parent_port):
        """Find a descendant connected to a given port of a given device, or None."""
        if isinstance(parent_name, bytes):
            parent_name = parent_name.decode()
        if isinstance(parent_port, bytes):
            parent_port = parent_port.decode()
        for name, connection in self.child_list.items():
            if connection.parent_name == parent_name and connection.parent_port == parent_port:
                return connection

        # This is done separately to the above iteration for speed.
        # We search for all children first, before going down another layer.
        for name, connection in self.child_list.items():
            result = connection.find_child(parent_name, parent_port)
            if result is not None:
                return result

        return None

    def find_by_name(self, name):
        """Find a descendant by name, or None."""
        name = ensure_str(name)
        for device_name, connection in self.child_list.items():
            if device_name == name:
                return connection
            else:
                result = connection.find_by_name(name)
                if result is not None:
                    return result
        return None
